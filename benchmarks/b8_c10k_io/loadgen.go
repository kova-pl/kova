// Dependency-free loopback client for the B8 persistent-connection workload.
package main

import (
	"bufio"
	"bytes"
	"encoding/json"
	"flag"
	"fmt"
	"io"
	"net"
	"os"
	"sort"
	"strconv"
	"sync"
	"time"
)

const (
	dialConcurrency = 32
	heartbeatPeriod = 100 * time.Millisecond
	dialTimeout     = 10 * time.Second
	requestTimeout  = 30 * time.Second
)

type fixture struct {
	wire     []byte
	body     []byte
	checksum int64
}

func requestFixture(target, body string, checksum int64) fixture {
	return fixture{
		wire:     []byte("GET " + target + " HTTP/1.1\r\nHost: localhost\r\nConnection: keep-alive\r\n\r\n"),
		body:     []byte(body),
		checksum: checksum,
	}
}

type client struct {
	socket *net.TCPConn
	reader *bufio.Reader
}

func (c client) exchange(f fixture) error {
	if err := c.socket.SetDeadline(time.Now().Add(requestTimeout)); err != nil {
		return err
	}
	if n, err := c.socket.Write(f.wire); err != nil {
		return err
	} else if n != len(f.wire) {
		return io.ErrShortWrite
	}
	status, err := c.reader.ReadSlice('\n')
	if err != nil {
		return fmt.Errorf("read response status: %w", err)
	}
	if !bytes.Equal(status, []byte("HTTP/1.1 200 OK\r\n")) {
		return fmt.Errorf("unexpected status %q", status)
	}
	length, headerBytes, jsonBody := -1, len(status), false
	for {
		line, err := c.reader.ReadSlice('\n')
		if err != nil {
			return err
		}
		headerBytes += len(line)
		if headerBytes > 4096 || !bytes.HasSuffix(line, []byte("\r\n")) {
			return fmt.Errorf("invalid response header framing")
		}
		if len(line) == 2 {
			break
		}
		name, value, found := bytes.Cut(line, []byte(":"))
		if !found || len(name) == 0 {
			return fmt.Errorf("invalid response header %q", line)
		}
		value = bytes.TrimSpace(value)
		switch {
		case bytes.EqualFold(name, []byte("Content-Length")):
			if length >= 0 {
				return fmt.Errorf("repeated Content-Length")
			}
			length, err = strconv.Atoi(string(value))
			if err != nil || length < 0 {
				return fmt.Errorf("invalid Content-Length %q", value)
			}
		case bytes.EqualFold(name, []byte("Content-Type")):
			jsonBody = bytes.Equal(value, []byte("application/json"))
		case bytes.EqualFold(name, []byte("Connection")):
			if !bytes.EqualFold(value, []byte("keep-alive")) {
				return fmt.Errorf("unexpected Connection %q", value)
			}
		case bytes.EqualFold(name, []byte("Transfer-Encoding")):
			return fmt.Errorf("unexpected Transfer-Encoding %q", value)
		}
	}
	if !jsonBody || length != len(f.body) {
		return fmt.Errorf("unexpected body framing (JSON %t, length %d)", jsonBody, length)
	}
	body, err := c.reader.Peek(length)
	if err != nil {
		return err
	}
	if !bytes.Equal(body, f.body) {
		return fmt.Errorf("unexpected body %q", body)
	}
	_, err = c.reader.Discard(length)
	return err
}

type workerResult struct {
	heartbeats int64
	missed     int64
	checksum   int64
	err        error
}

type result struct {
	Connections      int     `json:"connections"`
	Active           int     `json:"active_connections"`
	Idle             int     `json:"idle_connections"`
	Requests         int     `json:"requests"`
	Heartbeats       int64   `json:"heartbeats"`
	MissedHeartbeats int64   `json:"missed_heartbeat_ticks"`
	Errors           int     `json:"errors"`
	ResponseChecksum int64   `json:"response_checksum"`
	ElapsedNS        int64   `json:"elapsed_ns"`
	QPS              float64 `json:"qps"`
	ActiveQPS        float64 `json:"active_qps"`
	P50US            float64 `json:"p50_us"`
	P99US            float64 `json:"p99_us"`
	P999US           float64 `json:"p999_us"`
	MaxUS            float64 `json:"max_us"`
}

func nearestRank(sorted []int64, perThousand int) float64 {
	return float64(sorted[(len(sorted)*perThousand+999)/1000-1]) / 1000
}

func heartbeat(c client, start time.Time, index, idle int, stop <-chan struct{}, f fixture) (out workerResult) {
	// Spread the idle clients uniformly across a period.
	next := start.Add(heartbeatPeriod * time.Duration(index+1) / time.Duration(idle))
	timer := time.NewTimer(time.Until(next))
	defer timer.Stop()
	for {
		select {
		case <-stop:
			return out
		case <-timer.C:
		}
		select {
		case <-stop:
			return out
		default:
		}
		// Coalesce ticks when the client wakes late. Keep the original phase.
		if late := time.Since(next); late >= heartbeatPeriod {
			missed := late / heartbeatPeriod
			out.missed += int64(missed)
			next = next.Add(missed * heartbeatPeriod)
		}
		if err := c.exchange(f); err != nil {
			out.err = err
			return out
		}
		out.heartbeats++
		next = next.Add(heartbeatPeriod)
		if late := time.Since(next); late >= 0 {
			missed := late/heartbeatPeriod + 1
			out.missed += int64(missed)
			next = next.Add(missed * heartbeatPeriod)
		}
		timer.Reset(time.Until(next))
	}
}

func run(port, connections, perActive int) (result, error) {
	active := (connections + 4) / 5
	idle := connections - active
	out := result{Connections: connections, Active: active, Idle: idle}
	address := fmt.Sprintf("127.0.0.1:%d", port)
	hb := requestFixture("/heartbeat", `{"ok":true}`, 0)
	var fixtures [8]fixture
	for i := range fixtures {
		seed := 12345 + i
		checksum := int64((seed*6789 + 17) % 1000003)
		fixtures[i] = requestFixture(fmt.Sprintf("/io?%d", seed), fmt.Sprintf(`{"checksum":%d}`, checksum), checksum)
	}

	clients := make([]client, connections)
	defer func() {
		for _, c := range clients {
			if c.socket != nil {
				c.socket.Close()
			}
		}
	}()
	errs := make([]error, connections)
	var setup sync.WaitGroup
	for worker := range min(dialConcurrency, connections) {
		setup.Go(func() {
			for index := worker; index < connections; index += dialConcurrency {
				socket, err := net.DialTimeout("tcp4", address, dialTimeout)
				if err == nil {
					tcp := socket.(*net.TCPConn)
					clients[index] = client{tcp, bufio.NewReaderSize(tcp, 1024)}
					// After the final exchange drains, close with RST to free Darwin's
					// finite source-port pool for the next round immediately.
					err = tcp.SetLinger(0)
					if err == nil {
						err = clients[index].exchange(hb)
					}
				}
				if err != nil {
					errs[index] = fmt.Errorf("connection %d setup: %w", index, err)
					return
				}
			}
		})
	}
	setup.Wait()
	var firstError error
	for _, err := range errs {
		if err != nil {
			out.Errors++
			if firstError == nil {
				firstError = err
			}
		}
	}
	if firstError != nil {
		return out, firstError
	}

	latencies := make([]int64, active*perActive)
	workers := make([]workerResult, connections)
	start, stop := make(chan struct{}), make(chan struct{})
	var before time.Time
	var activeDone, idleDone sync.WaitGroup
	for index, c := range clients {
		if index >= active {
			idleDone.Go(func() {
				<-start
				workers[index] = heartbeat(c, before, index-active, idle, stop, hb)
			})
			continue
		}
		activeDone.Go(func() {
			<-start
			for i := range perActive {
				f := fixtures[(index+i)%len(fixtures)]
				before := time.Now()
				err := c.exchange(f)
				if err != nil {
					workers[index].err = fmt.Errorf("request %d: %w", i+1, err)
					return
				}
				latencies[index*perActive+i] = time.Since(before).Nanoseconds()
				// The response bytes matched the exact fixture, including its checksum.
				workers[index].checksum += f.checksum
			}
		})
	}

	before = time.Now()
	close(start)
	activeDone.Wait()
	close(stop)
	idleDone.Wait()
	elapsed := time.Since(before)
	for index, w := range workers {
		if w.err == nil && index >= active && w.heartbeats == 0 {
			w.err = fmt.Errorf("no heartbeat completed during the measurement")
		}
		if w.err != nil {
			out.Errors++
			if firstError == nil {
				firstError = fmt.Errorf("connection %d: %w", index, w.err)
			}
		}
		out.ResponseChecksum += w.checksum
		out.Heartbeats += w.heartbeats
		out.MissedHeartbeats += w.missed
	}
	if firstError != nil {
		return out, firstError
	}
	out.Requests = len(latencies)
	out.ElapsedNS = elapsed.Nanoseconds()
	out.ActiveQPS = float64(out.Requests) / elapsed.Seconds()
	out.QPS = float64(int64(out.Requests)+out.Heartbeats) / elapsed.Seconds()
	sort.Slice(latencies, func(i, j int) bool { return latencies[i] < latencies[j] })
	out.P50US, out.P99US = nearestRank(latencies, 500), nearestRank(latencies, 990)
	out.P999US, out.MaxUS = nearestRank(latencies, 999), nearestRank(latencies, 1000)
	return out, nil
}

func main() {
	port := flag.Int("port", 0, "loopback server port")
	connections := flag.Int("connections", 0, "simultaneous persistent HTTP/1.1 connections")
	requests := flag.Int("requests-per-active", 0, "measured requests per active connection")
	flag.Parse()
	if *port < 1 || *port > 65535 || *connections < 2 || *connections > 10000 ||
		*requests < 32 || *requests > 1000 || flag.NArg() != 0 {
		fmt.Fprintln(os.Stderr, "invalid load generator parameters")
		os.Exit(2)
	}
	out, err := run(*port, *connections, *requests)
	if encodeErr := json.NewEncoder(os.Stdout).Encode(out); encodeErr != nil {
		panic(encodeErr)
	}
	if err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
}

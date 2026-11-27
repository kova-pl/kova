package main

import (
	"encoding/json"
	"fmt"
	"html/template"
	"os"
	"strconv"
	"strings"
	"time"
)

const (
	bodyStart  = "<table><tbody><!--k:10-->"
	bodyEnd    = "<!--/k:10--></tbody></table>"
	cellStart  = `<tr><!--k:21--><td data-keel-node="21" aria-label="`
	cellMiddle = `"><!--k:21-->`
	cellEnd    = "<!--/k:21--></td><!--/k:21--></tr>"
)

var (
	textEscape = strings.NewReplacer("&", "&amp;", "<", "&lt;", ">", "&gt;")
	attrEscape = strings.NewReplacer("&", "&amp;", "<", "&lt;", ">", "&gt;", "\"", "&quot;", "'", "&#39;")
)

type row struct {
	ID    string
	Label string
}

type table struct {
	Keyed bool
	Rows  []row
}

// html/template escapes double quotes as &#34;. Convert its value chunks to
// Keel's spelling before they reach the output buffer.
type canonicalWriter struct{ *strings.Builder }

func (writer canonicalWriter) Write(chunk []byte) (int, error) {
	writer.WriteString(strings.ReplaceAll(string(chunk), "&#34;", "&quot;"))
	return len(chunk), nil
}

func main() {
	mode, profile := os.Args[1], os.Args[2]
	iterations, err := strconv.Atoi(os.Args[3])
	check(err)
	warmup, err := strconv.Atoi(os.Args[4])
	check(err)
	data := table{profile == "keyed", make([]row, 1000)}
	for i := range data.Rows {
		id := strconv.Itoa(i + 1001)
		data.Rows[i] = row{id, id + ` <script>&"'`}
	}
	var templateRenderer *template.Template
	if mode == "template" {
		// html/template strips source comments. Keep trusted, fixed anchors
		// and the hexadecimal key marker as explicit template values.
		templateRenderer = template.Must(template.New("table").Funcs(template.FuncMap{
			"text": func(value string) template.HTML { return template.HTML(textEscape.Replace(value)) },
			"mark": func(id string) template.HTML {
				return template.HTML(fmt.Sprintf("<!--keel-row:%x-->", id))
			},
			"anchor": func(value string) template.HTML { return template.HTML(value) },
		}).Parse(`<table><tbody>{{anchor "<!--k:10-->"}}{{range .Rows}}{{if $.Keyed}}{{mark .ID}}{{end}}` +
			`<tr>{{anchor "<!--k:21-->"}}<td data-keel-node="21" aria-label="{{.Label}}">` +
			`{{anchor "<!--k:21-->"}}{{text .Label}}{{anchor "<!--/k:21-->"}}</td>{{anchor "<!--/k:21-->"}}</tr>` +
			`{{if $.Keyed}}{{anchor "<!--/keel-row-->"}}{{end}}{{end}}{{anchor "<!--/k:10-->"}}</tbody></table>`))
	}
	render := func() string {
		var out strings.Builder
		out.Grow(200 * 1024)
		if mode == "template" {
			check(templateRenderer.Execute(canonicalWriter{&out}, data))
		} else {
			out.WriteString(bodyStart)
			for _, row := range data.Rows {
				if data.Keyed {
					out.WriteString("<!--keel-row:")
					for _, digit := range []byte(row.ID) {
						out.WriteByte('3')
						out.WriteByte(digit)
					}
					out.WriteString("-->")
				}
				out.WriteString(cellStart)
				_, _ = attrEscape.WriteString(&out, row.Label)
				out.WriteString(cellMiddle)
				_, _ = textEscape.WriteString(&out, row.Label)
				out.WriteString(cellEnd)
				if data.Keyed {
					out.WriteString("<!--/keel-row-->")
				}
			}
			out.WriteString(bodyEnd)
		}
		return out.String()
	}
	for i := 0; i < warmup; i++ {
		render()
	}
	var html string
	samples := make([]int64, iterations)
	for i := range samples {
		start := time.Now()
		html = render()
		samples[i] = time.Since(start).Nanoseconds()
	}
	check(os.WriteFile(os.Args[5], []byte(html), 0600))
	check(json.NewEncoder(os.Stdout).Encode(map[string]any{"samples_ns": samples}))
}

func check(err error) {
	if err != nil {
		panic(err)
	}
}

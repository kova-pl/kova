package main

import (
	"strconv"
	"strings"
)

type order struct {
	id, qty, unit int
	sku           string
}

func decimal(s string) int {
	if s[0] == '0' {
		return -1
	}
	n := 0
	for i := range len(s) {
		if s[i] < '0' || s[i] > '9' {
			return -1
		}
		n = n*10 + int(s[i]-'0')
	}
	return n
}

func parseOrder(s string) (order, bool) {
	n := len(s)
	// Canonical order records use six, two and five digits respectively.
	if n < 49 || n > 300 || s[:6] != `{"id":` || s[12:20] != `,"sku":"` ||
		s[n-24:n-16] != `","qty":` || s[n-14:n-6] != `,"unit":` || s[n-1] != '}' {
		return order{}, false
	}
	id, qty, unit := decimal(s[6:12]), decimal(s[n-16:n-14]), decimal(s[n-6:n-1])
	sku := s[20 : n-24]
	if id < 0 || qty < 0 || unit < 0 || len(sku) < 5 || !strings.HasPrefix(sku, "sku-") {
		return order{}, false
	}
	for i := 4; i < len(sku); i++ {
		c := sku[i]
		if !(c >= 'a' && c <= 'z' || c >= '0' && c <= '9' || c == '-') {
			return order{}, false
		}
	}
	return order{id, qty, unit, strings.Clone(sku)}, true
}

func formatOrder(o order) string {
	var b strings.Builder
	b.Grow(40 + len(o.sku))
	b.WriteString(`{"id":`)
	b.WriteString(strconv.Itoa(o.id))
	b.WriteString(`,"sku":"`)
	b.WriteString(o.sku)
	b.WriteString(`","total":`)
	b.WriteString(strconv.Itoa(o.qty * o.unit))
	b.WriteByte('}')
	return b.String()
}

func orderFixture(id int, sku string, qty, unit int) string {
	return `{"id":` + strconv.Itoa(id) + `,"sku":"` + sku +
		`","qty":` + strconv.Itoa(qty) + `,"unit":` + strconv.Itoa(unit) + "}"
}

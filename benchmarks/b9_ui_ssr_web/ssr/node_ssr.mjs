import {writeFileSync} from "node:fs"

const [profile, iterations, warmup, output] = process.argv.slice(2)
const keyed = profile === "keyed"
const entities = {"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}
const entity = character => entities[character]
const rows = Array.from({length: 1000}, (_, index) => {
  const id = String(index + 1001)
  return {id, label: id + " <script>&\"'"}
})

function render() {
  let html = "<table><tbody><!--k:10-->"
  for (const {id, label} of rows) {
    if (keyed) html += "<!--keel-row:" + id.replace(/\d/g, "3$&") + "-->"
    html += '<tr><!--k:21--><td data-keel-node="21" aria-label="' +
      label.replace(/[&<>"']/g, entity) + '"><!--k:21-->' +
      label.replace(/[&<>]/g, entity) + "<!--/k:21--></td><!--/k:21--></tr>"
    if (keyed) html += "<!--/keel-row-->"
  }
  // Include flattening and UTF-8 materialization before handing off the bytes.
  return Buffer.from(html + "<!--/k:10--></tbody></table>")
}

for (let i = 0; i < Number(warmup); i++) render()
let html
const samples = []
for (let i = 0; i < Number(iterations); i++) {
  const start = process.hrtime.bigint()
  html = render()
  samples.push(Number(process.hrtime.bigint() - start))
}
writeFileSync(output, html)
console.log(JSON.stringify({samples_ns: samples}))

/* SPDX-License-Identifier: Apache-2.0 */
// Orch v3 PNG bytes packaged in a same-origin module for the fixed static allowlist.
import {el} from "./dom.js";

const png = {
  "app-icon": "iVBORw0KGgoAAAANSUhEUgAAADAAAAAwCAMAAABg3Am1AAAAG1BMVEUAAAD////o9/6o4PdPw+8pq+Ibf7gLT3zkVy4ZGTWKAAAAAXRSTlMAQObYZgAAARRJREFUeNrdltsSwyAIRI2b1P//4waMIl4g9rE74zSZ2dOCIjTETYWfgOuWZyye8Dx7RPUEej4OjxBPA+AFgAxkAV5E5LmBzyMLEE+ob7AA8YSGh/cDKEAE6N3+frDKScNCxI62NASgz7JaYKilgmhA2SdA6mQBlEoaxAliUd7svxoxYQCx8zMB6wKx/6xiQldA0BtOwHm2REr6eOZAPiUfyCEVPxE5pDaoBXDcegGUkDTwIofXwHZI20lvb+v2wa1Kw8xhUnwOMJS3UXwPoYU1ML2ifTcZmwA1HFlYA/WydwCiQiYANwNZcQ7oZqIBhdQZp7vP2CzHGQf4E0XPOAv40xlnb5J4yozz/NUjMw7e35Ps+QKieBwvWWqyDwAAAABJRU5ErkJggg==",
  "launch": "iVBORw0KGgoAAAANSUhEUgAAACAAAAAgCAMAAABEpIrGAAAAG1BMVEUAAAD////o9/6o4PdPw+8pq+Ibf7gLT3zkVy4ZGTWKAAAAAXRSTlMAQObYZgAAAHdJREFUeNq100sOgCAMBFA+LXP/G0stGFQUKzo7wkugE3BhEPc1YE5pBjAL2BMLYK6gJVbgcwTE2AfeF3ENiF4DoD0C6IPtkicAKKhjytoCgB5QMgdk2KcgrqlAVxYQglYrPUvbtWgLKBFBdPOqhyCLw74Z/PF5FxppDD0lldv/AAAAAElFTkSuQmCC",
  "runs": "iVBORw0KGgoAAAANSUhEUgAAACAAAAAgCAMAAABEpIrGAAAAG1BMVEUAAAD////o9/6o4PdPw+8pq+Ibf7gLT3zkVy4ZGTWKAAAAAXRSTlMAQObYZgAAAF5JREFUeNrN08EOgDAIA1BY4/j/P3ZZlHAoGjM09sCFt6wXpN1E/gOMJAIzzYQc7zUTDtgnOMFG0zvwAKjqHCHVoLzkG2C9JIA5PPXgugMXY++ACkTQQBPvItl/cXo7+O8NWgBKeP8AAAAASUVORK5CYII=",
  "lock": "iVBORw0KGgoAAAANSUhEUgAAACAAAAAgCAMAAABEpIrGAAAAG1BMVEUAAAD////o9/6o4PdPw+8pq+Ibf7gLT3zkVy4ZGTWKAAAAAXRSTlMAQObYZgAAAF9JREFUeNrF09EKwCAIheFQtPd/4zg5Vg2hGWv9V0HfhUglmpS+BFrLtRWg2oNGYoCvAJjXgJ3PAHkEHgEiHjASBRivAQz6PxC73wqGPdzAXzWezntAxE7De5iCfZ+3AG8BDnEBCwgtAAAAAElFTkSuQmCC",
  "quota": "iVBORw0KGgoAAAANSUhEUgAAACAAAAAgCAMAAABEpIrGAAAAG1BMVEUAAAD////o9/6o4PdPw+8pq+Ibf7gLT3zkVy4ZGTWKAAAAAXRSTlMAQObYZgAAAFlJREFUeNrd0zkOwCAMRFFiTHz/GyMwhKWAcSrEb+dJpsHRJncfCDnmfyB8cc4KdHpKPcHAOKdEKsHBOOsZFMwH0tweioJ+VlCPWIGUbOBdhAEivwgDp3+cCFSjCtlpjLbnAAAAAElFTkSuQmCC",
  "worker": "iVBORw0KGgoAAAANSUhEUgAAACAAAAAgCAMAAABEpIrGAAAAG1BMVEUAAAD////o9/6o4PdPw+8pq+Ibf7gLT3zkVy4ZGTWKAAAAAXRSTlMAQObYZgAAAJVJREFUeNql04sOhSAIBmAVgvd/48TjBchyev614eZH81IhLRI2AeZ8AYzRi12A+CdYLjIlonQOLpUTcLlMQFR5AOmxoK02qH5mjr0YQCSAZa4Xoh/ZAlxeXosAAA+Qe5kAv0gPAMYu89iAcUxUnjLK0wZUQlSLA/6oZYsy/XJZo99cN6m0/lfQ+t0nByrTb3IJjv7uG9p+CxNFlBVTAAAAAElFTkSuQmCC",
};
const decoded = new Map();

export function chip(name, size) {
  const canvas = el("canvas", {width: size, height: size, class: "chip-image", "aria-hidden": "true"});
  if (!decoded.has(name)) {
    const bytes = Uint8Array.from(atob(png[name]), character => character.charCodeAt(0));
    decoded.set(name, createImageBitmap(new Blob([bytes], {type: "image/png"})));
  }
  decoded.get(name).then(bitmap => {
    const context = canvas.getContext("2d");
    context.imageSmoothingEnabled = size === 24;
    context.drawImage(bitmap, 0, 0, size, size);
  }).catch(() => {});
  return canvas;
}

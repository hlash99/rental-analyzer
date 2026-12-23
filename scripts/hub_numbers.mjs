import { readFileSync } from "node:fs";
import { createRequire } from "node:module";
const Deal = createRequire(import.meta.url)("../deal.js");
console.log(JSON.stringify(Deal.hub(JSON.parse(readFileSync(process.argv[2], "utf8")))));

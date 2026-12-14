import assert from "node:assert/strict";
import { MAX_INPUT_CHARS, promptInput } from "../../homebase/static/views/terminal-input.js";

assert.equal(promptInput("hello", false), "hello\r");
assert.equal(promptInput("hello", true), "\x1b[200~hello\x1b[201~\r");
assert.equal(promptInput("one\r\ntwo\nthree", true), "\x1b[200~one\rtwo\rthree\x1b[201~\r");
assert.equal(promptInput("  keep spaces  ", false), "  keep spaces  \r");
assert.equal(promptInput("café 🚀", false), "café 🚀\r");
assert.throws(() => promptInput("one\ntwo", false), /multiline/);
assert.throws(() => promptInput(" \n ", true), /Write a prompt/);
assert.throws(() => promptInput("hello\x1b[201~", true), /control characters/);
assert.throws(() => promptInput("x".repeat(MAX_INPUT_CHARS), true), /too long/);
assert.throws(() => promptInput("x".repeat(MAX_INPUT_CHARS), false), /too long/);
assert.equal([...promptInput("🚀".repeat(MAX_INPUT_CHARS - 1), false)].length, MAX_INPUT_CHARS);
console.log("ok: prompt framing, multiline, Unicode, size and control character handling");

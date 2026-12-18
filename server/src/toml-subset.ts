// A strict subset of TOML 1.0, for reading root keys where a misreading could
// make intake refuse a submission that Python's tomllib reads differently.
//
// parseTomlSubset returns the root table's scalar and array values only when
// every byte of the document lies in this subset, and returns null otherwise.
// The subset is chosen so that acceptance implies tomllib accepts the same
// document with the same root values: bare keys, single and array-of-tables
// headers with one bare key, basic and literal strings (single and
// multi-line), decimal integers, booleans, and arrays of those scalars.
// Anything else (dotted or quoted keys, inline tables, floats, dates, nested
// arrays, ambiguous quote runs, a byte order mark, duplicate keys or tables)
// yields null, which callers treat as undecidable.

export type TomlScalar = string | boolean | number;
export type TomlValue = TomlScalar | readonly TomlScalar[];

const BARE_KEY = /[A-Za-z0-9_-]/u;

class Undecidable extends Error {}

function fail(): never {
  throw new Undecidable();
}

// TOML forbids these in comments and strings; tab is allowed.
function forbiddenControl(code: number): boolean {
  return (code <= 0x08) || (code >= 0x0a && code <= 0x1f) || code === 0x7f;
}

class Scanner {
  index = 0;

  constructor(readonly text: string) {}

  peek(offset = 0): string {
    return this.text[this.index + offset] ?? "";
  }

  startsWith(token: string): boolean {
    return this.text.startsWith(token, this.index);
  }

  done(): boolean {
    return this.index >= this.text.length;
  }

  whitespace(): void {
    while (this.peek() === " " || this.peek() === "\t") this.index += 1;
  }

  // An optional comment followed by a newline or the end of the document.
  endOfLine(): void {
    this.whitespace();
    if (this.peek() === "#") {
      this.index += 1;
      while (!this.done() && this.peek() !== "\n" && this.peek() !== "\r") {
        if (forbiddenControl(this.text.charCodeAt(this.index))) fail();
        this.index += 1;
      }
    }
    if (this.done()) return;
    this.newline();
  }

  newline(): void {
    if (this.startsWith("\r\n")) this.index += 2;
    else if (this.peek() === "\n") this.index += 1;
    else fail();
  }

  bareKey(): string {
    const start = this.index;
    while (BARE_KEY.test(this.peek())) this.index += 1;
    if (this.index === start) fail();
    return this.text.slice(start, this.index);
  }

  escape(): string {
    const kind = this.peek();
    this.index += 1;
    const simple: Record<string, string> = { b: "\b", t: "\t", n: "\n", f: "\f", r: "\r", "\"": "\"", "\\": "\\" };
    if (Object.hasOwn(simple, kind)) return simple[kind] ?? fail();
    const width = kind === "u" ? 4 : kind === "U" ? 8 : fail();
    const digits = this.text.slice(this.index, this.index + width);
    if (!new RegExp(`^[0-9A-Fa-f]{${String(width)}}$`, "u").test(digits)) fail();
    this.index += width;
    const code = Number.parseInt(digits, 16);
    if (code > 0x10ffff || (code >= 0xd800 && code <= 0xdfff)) fail();
    return String.fromCodePoint(code);
  }

  basicString(): string {
    this.index += 1;
    let value = "";
    for (;;) {
      const character = this.peek();
      if (character === "") fail();
      if (character === "\"") {
        this.index += 1;
        return value;
      }
      if (character === "\\") {
        this.index += 1;
        value += this.escape();
        continue;
      }
      if (forbiddenControl(this.text.charCodeAt(this.index))) fail();
      value += character;
      this.index += 1;
    }
  }

  literalString(): string {
    this.index += 1;
    const start = this.index;
    for (;;) {
      const character = this.peek();
      if (character === "") fail();
      if (character === "'") {
        const value = this.text.slice(start, this.index);
        this.index += 1;
        return value;
      }
      if (forbiddenControl(this.text.charCodeAt(this.index))) fail();
      this.index += 1;
    }
  }

  // Multi-line strings. Runs of more than three quotes may close with quotes in
  // the value, which this subset refuses rather than interprets.
  multilineString(quote: "\"" | "'"): string {
    const delimiter = quote.repeat(3);
    this.index += 3;
    if (this.startsWith("\r\n")) this.index += 2;
    else if (this.peek() === "\n") this.index += 1;
    let value = "";
    for (;;) {
      if (this.done()) fail();
      if (this.startsWith(delimiter)) {
        if (this.peek(3) === quote) fail();
        this.index += 3;
        return value;
      }
      const character = this.peek();
      if (character === "\r") {
        if (this.peek(1) !== "\n") fail();
        value += "\n";
        this.index += 2;
        continue;
      }
      if (character === "\n") {
        value += "\n";
        this.index += 1;
        continue;
      }
      if (quote === "\"" && character === "\\") {
        this.index += 1;
        // A line-ending backslash trims the newline and following whitespace.
        let lookahead = this.index;
        while (this.text[lookahead] === " " || this.text[lookahead] === "\t") lookahead += 1;
        if (this.text[lookahead] === "\n" || this.text.startsWith("\r\n", lookahead)) {
          this.index = lookahead;
          while (this.peek() === " " || this.peek() === "\t" || this.peek() === "\n" || this.startsWith("\r\n")) {
            this.index += this.startsWith("\r\n") ? 2 : 1;
          }
          continue;
        }
        value += this.escape();
        continue;
      }
      if (forbiddenControl(this.text.charCodeAt(this.index))) fail();
      value += character;
      this.index += 1;
    }
  }

  scalar(): TomlScalar {
    if (this.startsWith("\"\"\"")) return this.multilineString("\"");
    if (this.startsWith("'''")) return this.multilineString("'");
    if (this.peek() === "\"") return this.basicString();
    if (this.peek() === "'") return this.literalString();
    const token = /^(?:true|false|0|-?[1-9][0-9]{0,14})(?=[\t \r\n,\]#]|$)/u.exec(this.text.slice(this.index, this.index + 32))?.[0];
    if (token === undefined) fail();
    this.index += token.length;
    return token === "true" ? true : token === "false" ? false : Number(token);
  }

  // Whitespace, newlines, and comments between array elements.
  arraySpace(): void {
    for (;;) {
      this.whitespace();
      if (this.peek() === "#" || this.peek() === "\n" || this.peek() === "\r") {
        this.endOfLine();
        continue;
      }
      return;
    }
  }

  value(): TomlValue {
    if (this.peek() !== "[") return this.scalar();
    this.index += 1;
    const items: TomlScalar[] = [];
    for (;;) {
      this.arraySpace();
      if (this.peek() === "]") break;
      if (this.peek() === "[" || this.peek() === "{") fail();
      items.push(this.scalar());
      this.arraySpace();
      if (this.peek() === ",") {
        this.index += 1;
        continue;
      }
      if (this.peek() !== "]") fail();
      break;
    }
    this.index += 1;
    return items;
  }
}

export function parseTomlSubset(text: string): ReadonlyMap<string, TomlValue> | null {
  if (text.startsWith("﻿")) return null;
  const scanner = new Scanner(text);
  const root = new Map<string, TomlValue>();
  const tables = new Map<string, "table" | "array">();
  let current = new Set<string>();
  let inRoot = true;
  try {
    while (!scanner.done()) {
      scanner.whitespace();
      const next = scanner.peek();
      if (next === "#" || next === "\n" || next === "\r" || next === "") {
        scanner.endOfLine();
        continue;
      }
      if (next === "[") {
        const array = scanner.startsWith("[[");
        scanner.index += array ? 2 : 1;
        scanner.whitespace();
        const name = scanner.bareKey();
        scanner.whitespace();
        if (!scanner.startsWith(array ? "]]" : "]")) fail();
        scanner.index += array ? 2 : 1;
        const kind = array ? "array" : "table";
        if (root.has(name) || (tables.has(name) && (kind === "table" || tables.get(name) !== "array"))) fail();
        tables.set(name, kind);
        current = new Set();
        inRoot = false;
        scanner.endOfLine();
        continue;
      }
      const key = scanner.bareKey();
      scanner.whitespace();
      if (scanner.peek() !== "=") fail();
      scanner.index += 1;
      scanner.whitespace();
      const value = scanner.value();
      if (inRoot) {
        if (root.has(key)) fail();
        root.set(key, value);
      } else {
        if (current.has(key)) fail();
        current.add(key);
      }
      scanner.endOfLine();
    }
  } catch (error) {
    if (error instanceof Undecidable) return null;
    throw error;
  }
  return root;
}

// Match a terminal paste followed by one Enter. Multiline input needs bracketed paste
// so line breaks cannot accidentally submit several separate prompts.
export const MAX_INPUT_CHARS = 64 * 1024;

export function promptInput(text, bracketedPaste) {
  if (!text.trim()) throw new Error("Write a prompt first.");
  const normalized = text.replace(/\r\n?/g, "\n");
  if (/[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]/.test(normalized)) {
    throw new Error("The prompt contains terminal control characters. Remove them and try again.");
  }
  if (normalized.includes("\n") && !bracketedPaste) {
    throw new Error("This terminal is not ready for multiline paste. Use the terminal directly or send one line.");
  }
  const pasted = normalized.replace(/\n/g, "\r");
  const data = (bracketedPaste ? `\x1b[200~${pasted}\x1b[201~` : pasted) + "\r";
  // Python counts Unicode code points, rather than JavaScript's UTF-16 code units.
  if ([...data].length > MAX_INPUT_CHARS) throw new Error("The prompt is too long. Send a smaller prompt.");
  return data;
}

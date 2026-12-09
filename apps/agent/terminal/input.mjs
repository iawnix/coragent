/** Only a single slash command is executable; paths and multiline text are prompts. */
export function commandInput(text) {
  if (/[\r\n]/u.test(text)) return null;
  const match = /^\/([a-z][a-z0-9-]*)(?:[\t ]+(.*))?$/u.exec(text);
  return match ? { name: match[1], args: match[2] || '' } : null;
}

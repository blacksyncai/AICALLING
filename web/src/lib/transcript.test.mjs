import test from "node:test";
import assert from "node:assert/strict";
import { transcriptUpdate } from "./transcript.ts";

for (const fragments of [
  ["Let’s", "Let’s do", "Let’s do, uh", "Let’s do, uh, twelve."],
  ["What", "What do you have", "What do you have available next week?"],
  ["Jamie", "Jamie at", "Jamie at blacksync dot ai"],
]) {
  test("snapshot updates and duplicate finals: " + fragments.at(-1), () => {
    let lines = [];
    const say = (text, final, id = "a") => {
      lines = transcriptUpdate(lines, { id, text, who: "you", final });
    };
    fragments.forEach(t => say(t, false));
    say(fragments.at(-1), true);
    say(fragments.at(-1), true);
    say(fragments[0], false);
    assert.equal(lines.length, 1);
    assert.equal(lines[0].text, fragments.at(-1));
    say(fragments.at(-1), true, "b");
    say("Actually, one", true, "c");
    assert.equal(lines.length, 3);
  });
}

// The sample session an empty dashboard plays, so that a first visit shows
// what a run looks like. "Watch the sample" shows it at any other time. Nothing in it comes from a server or a model.
// Everything on screen is worked out from one number, the time since the
// start, so pausing, restarting and looping can't get out of step.
const demo = (() => {
  const TURNS = [
    {
      agent: "architect", reading: "reading the task", file: "todo.py", isNew: true,
      message: "Tasks live in a JSON file. I added load and add.", next: "reviewer",
      lines: [
        "+import json", "+from pathlib import Path", "+", "+STORE = Path(\"tasks.json\")", "+",
        "+def load():", "+    return json.loads(STORE.read_text())", "+",
        "+def add(title):", "+    tasks = load()", "+    tasks.append(title)", "+    STORE.write_text(json.dumps(tasks))",
      ],
    },
    {
      agent: "reviewer", reading: "reading todo.py", file: "todo.py", first: 4, pace: 3,
      message: "The first run would crash without tasks.json. Fixed.", next: "tester",
      lines: [
        " STORE = Path(\"tasks.json\")", " ", " def load():", "+    if not STORE.exists():", "+        return []",
        "     return json.loads(STORE.read_text())", " ", " def add(title):",
      ],
    },
    {
      agent: "tester", reading: "reading todo.py", file: "test_todo.py", isNew: true,
      message: "Added a test that saves a task and reads it back.", next: null,
      lines: [
        "+from pathlib import Path", "+from tempfile import TemporaryDirectory", "+from unittest import TestCase", "+",
        "+import todo", "+", "+class TodoTests(TestCase):", "+    def test_add(self):",
        "+        with TemporaryDirectory() as tmp:", "+            todo.STORE = Path(tmp, \"t\")",
        "+            todo.add(\"Milk\")", "+            saved = todo.load()", "+        self.assertEqual(saved, [\"Milk\"])",
      ],
    },
  ];
  const READ = 1300, HANDOFF = 1500, HOLD = 6000, MS_PER_CHAR = 15, MS_PER_LINE = 60;

  // When each turn starts, is done reading, is done writing, and has handed off.
  let end = 500;
  for (const turn of TURNS) {
    // Lines that were there before appear at once; only new ones are typed.
    turn.cost = turn.lines.map((line) => (line[0] === "+" ? (MS_PER_LINE + (line.length - 1) * MS_PER_CHAR) * (turn.pace || 1) : 0));
    turn.start = end;
    turn.write = turn.start + READ;
    turn.done = turn.write + turn.cost.reduce((a, b) => a + b, 0);
    end = turn.done + HANDOFF;
    turn.added = turn.lines.filter((line) => line[0] === "+").length;
  }

  const root = document.getElementById("demo");
  const playButton = document.getElementById("demo-play");
  const restartButton = document.getElementById("demo-restart");
  const files = document.getElementById("demo-files");
  const progress = document.getElementById("demo-progress");
  const links = [...root.querySelectorAll(".demo-link")];
  const calm = window.matchMedia("(prefers-reduced-motion: reduce)").matches;

  const panels = TURNS.map((turn, i) => {
    const panel = root.querySelectorAll(".demo-agent")[i];
    const rows = turn.lines.map((line, n) => {
      const row = document.createElement("div");
      row.className = line[0] === "+" ? "demo-line add" : "demo-line";
      for (const [cls, text] of [["ln", String((turn.first || 1) + n)], ["mk", line[0]], ["code", ""]]) {
        const cell = document.createElement("span");
        cell.className = cls;
        cell.textContent = text;
        row.appendChild(cell);
      }
      panel.querySelector(".demo-code").appendChild(row);
      return row;
    });
    panel.querySelector(".demo-file").textContent = turn.file;
    panel.querySelector(".demo-message").textContent = turn.message;
    panel.querySelector(".demo-next").textContent = turn.next ? `\u2192 handed off to ${turn.next}` : "\u2713 nothing left to do, run ends";
    return { panel, rows, status: panel.querySelector(".demo-status") };
  });

  let time = calm ? end : 0;
  let playing = !calm;
  let shown = false;
  let frame = null;
  let previous = null;

  function drawPanel(turn, { panel, rows, status }, current) {
    const state = time < turn.start ? "waiting" : time < turn.write ? "reading" : time < turn.done ? "writing" : "done";
    panel.dataset.state = state;
    // On a narrow screen only this one is unfolded.
    panel.classList.toggle("current", current);
    const text = { waiting: "waiting", reading: turn.reading, writing: `writing ${turn.file}`, done: "done" }[state];
    if (status.textContent !== text) status.textContent = text;

    let left = time - turn.write;
    let typing = state === "writing";
    rows.forEach((row, n) => {
      const line = turn.lines[n].slice(1);
      const visible = left >= 0;
      const share = turn.cost[n] ? Math.min(1, left / turn.cost[n]) : 1;
      const code = visible ? line.slice(0, Math.ceil(line.length * share)) : "";
      row.classList.toggle("shown", visible);
      row.classList.toggle("typing", typing && visible && share < 1);
      if (row.lastChild.textContent !== code) row.lastChild.textContent = code;
      left -= turn.cost[n];
    });
  }

  function draw() {
    let current = 0;
    TURNS.forEach((turn, i) => { if (time >= turn.start) current = i; });
    TURNS.forEach((turn, i) => drawPanel(turn, panels[i], i === current));
    links.forEach((link, i) => {
      const share = Math.max(0, Math.min(1, (time - TURNS[i].done) / HANDOFF));
      link.style.setProperty("--share", share);
      link.classList.toggle("moving", share > 0 && share < 1);
    });

    // Files change when a turn is applied, which is after it's finished.
    const applied = TURNS.filter((turn) => time >= turn.done);
    const added = new Map();
    for (const turn of applied) added.set(turn.file, (added.get(turn.file) || 0) + turn.added);
    const key = JSON.stringify([...added]);
    if (files.dataset.key !== key) {
      files.dataset.key = key;
      files.replaceChildren(...[...added].map(([name, count]) => {
        const chip = document.createElement("span");
        const stat = document.createElement("b");
        chip.className = "demo-chip";
        stat.textContent = `+${count}`;
        chip.append(name, stat);
        return chip;
      }));
      if (!added.size) files.textContent = "empty";
    }
    progress.textContent = `${applied.length} of ${TURNS.length} turns`;
  }

  function drawControls() {
    const text = playing ? "Pause" : time >= end ? "Play" : "Resume";
    if (playButton.textContent !== text) playButton.textContent = text;
  }

  function tick(now) {
    // A tab in the background gets no frames, so don't jump ahead after one.
    time += Math.min(100, now - (previous ?? now));
    previous = now;
    if (time >= end + HOLD) time = 0;
    draw();
    frame = requestAnimationFrame(tick);
  }

  function update() {
    cancelAnimationFrame(frame);
    previous = null;
    if (!shown) return;
    draw();
    drawControls();
    if (playing) frame = requestAnimationFrame(tick);
  }

  playButton.addEventListener("click", () => {
    playing = !playing;
    if (playing && time >= end) time = 0;
    update();
  });
  function restart() {
    time = 0;
    playing = true;
    update();
  }
  restartButton.addEventListener("click", restart);

  return {
    restart,
    isShown: () => shown,
    show(wanted) {
      if (wanted === shown) return;
      shown = wanted;
      root.hidden = !shown;
      update();
    },
  };
})();

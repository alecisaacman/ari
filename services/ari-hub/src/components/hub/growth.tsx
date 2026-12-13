"use client";

import { useEffect, useRef, useState } from "react";

import type { BuildDay, DemoRun, Growth as GrowthView } from "@/src/core/ari-spine/brain-bridge";

type Frame = { at: number; text: string };

// An asciicast v2 recording: a header line, then [seconds, "o", text] events.
function parseCast(cast: string): Frame[] {
  const frames: Frame[] = [];
  for (const line of cast.split("\n").slice(1)) {
    if (!line.trim()) continue;
    try {
      const [at, kind, text] = JSON.parse(line) as [number, string, string];
      if (kind === "o") frames.push({ at, text });
    } catch {
      // A broken line is skipped, not fatal.
    }
  }
  return frames;
}

function when(iso: string): string {
  const date = new Date(iso);
  return Number.isNaN(date.getTime())
    ? iso
    : date.toLocaleString(undefined, { month: "short", day: "numeric", hour: "numeric", minute: "2-digit" });
}

const AGENTS: Record<string, string> = { claude: "Claude Code", codex: "Codex" };

// "2026-12-12" is the night's own date; shown without shifting it by the time zone.
function night(date: string): string {
  const parsed = new Date(`${date}T12:00:00`);
  return Number.isNaN(parsed.getTime())
    ? date
    : parsed.toLocaleDateString(undefined, { weekday: "short", month: "short", day: "numeric" });
}

// One night the loop worked on a build: what it recorded, and which agents ran.
function BuildDayCard({ day }: { day: BuildDay }) {
  const agents = Object.entries(day.runs)
    .map(([name, count]) => `${AGENTS[name] ?? name} ${count}`)
    .join(", ");
  return (
    <li className={`content-card growth-card ${day.failed ? "is-failed" : "is-passed"}`}>
      <div className="content-meta">
        <span className={`growth-result ${day.failed ? "is-failed" : "is-passed"}`}>{day.failed ? "Failed" : "Build night"}</span>
        <span className="content-date">{night(day.night)}</span>
        {agents ? <span className="content-date">Runs: {agents}</span> : null}
      </div>
      <p className="growth-feature">{day.outcome || "The loop recorded nothing for this night."}</p>
    </li>
  );
}

// Growth: the nights ARI worked on a build, then every demo ARI ran of its own features,
// newest first, with a replay of each.
export function Growth({ growth }: { growth: GrowthView }) {
  const days = growth.days ?? [];
  return (
    <div className="content">
      <header className="content-head">
        <p className="content-kicker">Growth</p>
        <h1>ARI, showing what it can do</h1>
        <p>
          When a feature is new or changed, ARI runs a demo of it for real, checks that it held up, and keeps the recording.
          {growth.total > 0 ? ` ${growth.passed} of ${growth.total} demos held up.` : ""}
        </p>
      </header>
      <h2 className="content-kicker growth-section">Build days</h2>
      {days.length === 0 ? (
        <section className="hub-panel">
          <p className="hub-quiet">
            No build nights yet. The self-improvement loop adds one each night it builds something you approved.
          </p>
        </section>
      ) : (
        <ul className="content-list">
          {days.map((day) => (
            <BuildDayCard key={day.night} day={day} />
          ))}
        </ul>
      )}
      <h2 className="content-kicker growth-section">Demos</h2>
      {growth.runs.length === 0 ? (
        <section className="hub-panel">
          <p className="hub-quiet">No demos yet. ARI runs its first one tonight after 10:30 PM.</p>
        </section>
      ) : (
        <ul className="content-list">
          {growth.runs.map((run) => (
            <DemoCard key={`${run.demo_id}-${run.cast_file}`} run={run} />
          ))}
        </ul>
      )}
    </div>
  );
}

function DemoCard({ run }: { run: DemoRun }) {
  return (
    <li className={`content-card growth-card ${run.passed ? "is-passed" : "is-failed"}`}>
      <div className="content-meta">
        <span className={`growth-result ${run.passed ? "is-passed" : "is-failed"}`}>{run.passed ? "Held up" : "Failed"}</span>
        <span className="content-date">{when(run.ran_at)}</span>
        <span className="content-date">version {run.version}</span>
      </div>
      <h2 className="growth-title">{run.title}</h2>
      <p className="growth-feature">{run.feature}</p>
      {run.caption ? (
        <p className="growth-caption">
          {run.caption} <span className="content-date">Captioned by {run.captioned_by}.</span>
        </p>
      ) : null}
      <ol className="growth-steps">
        {run.steps.map((step) => (
          <li key={step.name} className={step.passed ? "is-passed" : "is-failed"}>
            <strong>{step.name}</strong>
            <span>{step.shown}</span>
            {!step.passed && step.why ? <span className="growth-why">{step.why}</span> : null}
          </li>
        ))}
      </ol>
      <Replay run={run} />
    </li>
  );
}

// Plays the recording back at its real timing, in a terminal-like box.
function Replay({ run }: { run: DemoRun }) {
  const [frames, setFrames] = useState<Frame[] | null>(null);
  const [shown, setShown] = useState("");
  const [playing, setPlaying] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const timers = useRef<number[]>([]);

  useEffect(() => () => timers.current.forEach((timer) => window.clearTimeout(timer)), []);

  async function play() {
    setError(null);
    timers.current.forEach((timer) => window.clearTimeout(timer));
    timers.current = [];
    let loaded = frames;
    if (!loaded) {
      try {
        const response = await fetch(`/api/growth/${encodeURIComponent(run.demo_id)}/${encodeURIComponent(run.cast_file)}`);
        const payload = await response.json();
        if (!response.ok) throw new Error(payload.error || "The recording didn't load.");
        loaded = parseCast(payload.cast as string);
        setFrames(loaded);
      } catch (cause) {
        setError(cause instanceof Error ? cause.message : "The recording didn't load.");
        return;
      }
    }
    setShown("");
    setPlaying(true);
    loaded.forEach((frame, index) => {
      timers.current.push(
        window.setTimeout(() => {
          setShown((current) => current + frame.text);
          if (index === loaded.length - 1) setPlaying(false);
        }, frame.at * 1000)
      );
    });
    if (loaded.length === 0) setPlaying(false);
  }

  return (
    <div className="growth-replay">
      <button type="button" onClick={play} disabled={playing}>
        {playing ? "Playing" : frames ? "Replay" : "Watch the demo"}
      </button>
      {error ? <p className="growth-why">{error}</p> : null}
      {frames ? <pre className="growth-screen">{shown}</pre> : null}
    </div>
  );
}

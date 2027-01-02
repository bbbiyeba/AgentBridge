import { Component, useEffect, useRef, useState } from "react";
import type { CSSProperties, FormEvent, ReactNode } from "react";
import { Analytics } from "@vercel/analytics/react";
import {
  ApiError,
  calendlyEmbedUrl,
  driveFileUrl,
  fetchFigmaImages,
  fetchGitHubStats,
  getIntegrations,
  sendContact,
  useIntegrations,
} from "./integrations";
import type { FigmaImage, GitHubStats } from "./integrations";
import { ArrowUpRight, Check, GitBranch, Star } from "./icons";

const REPO = "https://github.com/bbbiyeba/AgentBridge";
const DASHBOARD = "https://agent-bridge-one.vercel.app/app";

function External({ href, className, children }: { href: string; className?: string; children: ReactNode }) {
  return (
    <a href={href} target="_blank" rel="noopener noreferrer" className={className}>
      {children}
    </a>
  );
}

function Section({ id, title, aside, children }: { id?: string; title: string; aside?: ReactNode; children: ReactNode }) {
  return (
    <section id={id} className="wrap pt-20 md:pt-28">
      <div className="flex flex-wrap items-baseline justify-between gap-x-8 gap-y-3 mb-8">
        <h2 className="text-2xl md:text-3xl font-bold" style={{ fontFamily: "var(--font-display)", letterSpacing: "-0.015em" }}>
          {title}
        </h2>
        {aside}
      </div>
      {children}
    </section>
  );
}

// A recording of the sample session the dashboard plays, in a wide version
// and one for phones. The pause button is below it, because the browser's own
// controls would cover part of the picture. It doesn't start by itself for
// people who asked for less motion.
function DemoVideo() {
  const [narrow, setNarrow] = useState(() => window.matchMedia("(max-width: 700px)").matches);
  const video = useRef<HTMLVideoElement>(null);
  const [playing, setPlaying] = useState(false);
  const [calm] = useState(() => window.matchMedia("(prefers-reduced-motion: reduce)").matches);

  useEffect(() => {
    const query = window.matchMedia("(max-width: 700px)");
    const update = () => setNarrow(query.matches);
    query.addEventListener("change", update);
    return () => query.removeEventListener("change", update);
  }, []);

  const name = narrow ? "demo-tall" : "demo-wide";
  const [width, height] = narrow ? [700, 1056] : [2128, 848];
  return (
    <figure className="wrap">
      <video
        key={name}
        ref={video}
        src={`/${name}.mp4`}
        poster={`/${name}.jpg`}
        width={width}
        height={height}
        className="w-full h-auto block"
        autoPlay={!calm}
        muted
        loop
        playsInline
        onPlay={() => setPlaying(true)}
        onPause={() => setPlaying(false)}
        aria-label="Sample session: the architect writes a to-do app, the reviewer fixes a crash on the first run, and the tester adds a test."
      />
      <figcaption className="flex items-baseline justify-between gap-6 text-sm mt-3" style={{ color: "var(--color-muted)" }}>
        <span>
          A made-up sample session, simplified. On the{" "}
          <External href={DASHBOARD} className="link">real dashboard</External>, each turn appears in a list once it's
          finished.
        </span>
        <button
          type="button"
          className="link cursor-pointer"
          onClick={() => (playing ? video.current?.pause() : video.current?.play().catch(() => {}))}
        >
          {playing ? "Pause" : "Play"}
        </button>
      </figcaption>
    </figure>
  );
}

// The agents from config.example.yaml, without their role prompts.
const CONFIG = `agents:
  - name: architect
    provider: anthropic
    model: claude-sonnet-5
  - name: reviewer
    provider: openai
    model: gpt-5
  - name: tester
    provider: ollama
    model: llama3`;

const SETUP = `git clone https://github.com/bbbiyeba/AgentBridge.git
cd AgentBridge
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp config.example.yaml config.yaml
python -m agentbridge web`;

const FACTS = [
  {
    q: "Where does my code go?",
    a: "The files stay in a folder on your computer. On each turn, the agent's provider receives the task, the recent history and up to 60,000 characters of your files. With Ollama, that stays on your machine too.",
  },
  {
    q: "Does it run the code it writes?",
    a: "No. Agents only write files, and only inside the workspace folder. Read the code before you run it.",
  },
  {
    q: "What does it cost?",
    a: "AgentBridge is free. Anthropic and OpenAI charge you for each turn, through your own API key. Ollama models are free to run.",
  },
  {
    q: "What if an agent breaks something?",
    a: "Every turn is saved with a diff of each file it changed, and you can step back through the whole session. It doesn't undo changes for you, so keep your project in git.",
  },
];

// Web3Forms access keys are meant to be public client-side (they only let
// something send TO the registered email, not read anything) - safe to
// commit. Override via VITE_WEB3FORMS_ACCESS_KEY if it's ever rotated.
const WEB3FORMS_ACCESS_KEY =
  import.meta.env.VITE_WEB3FORMS_ACCESS_KEY || "6f72d69b-efd9-4529-8d43-29411795dcb6";

async function sendViaWeb3Forms(data: FormData) {
  if (!WEB3FORMS_ACCESS_KEY) throw new Error("Contact form isn't configured yet (missing access key).");
  const body = new FormData();
  for (const field of ["name", "email", "message"]) body.append(field, String(data.get(field) ?? ""));
  body.append("access_key", WEB3FORMS_ACCESS_KEY);
  body.append("subject", "New message from the AgentBridge site");
  let res: Response;
  try {
    res = await fetch("https://api.web3forms.com/submit", {
      method: "POST",
      headers: { Accept: "application/json" },
      body,
      signal: AbortSignal.timeout(15000),
    });
  } catch {
    throw new Error("Could not reach the form service. Try again in a bit.");
  }
  // An error page (e.g. HTML 429) isn't JSON; report it as what it is.
  const result = await res.json().catch(() => null);
  if (!res.ok || !result?.success) {
    throw new Error(result?.message || `The form service returned an error (${res.status}). Try again in a bit.`);
  }
}

function ContactForm() {
  const [status, setStatus] = useState<"idle" | "sending" | "sent" | "error">("idle");
  const [errorMessage, setErrorMessage] = useState("");
  // State updates are async, so a fast double-click could start two sends
  // before the button re-renders as disabled. A ref blocks it synchronously.
  const inFlight = useRef(false);
  // The form (and the focused button) is replaced on success; move focus to
  // the confirmation so keyboard and screen-reader users land on it.
  const sentRef = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (status === "sent") sentRef.current?.focus();
  }, [status]);

  async function handleSubmit(e: FormEvent<HTMLFormElement>) {
    e.preventDefault();
    if (inFlight.current) return;
    inFlight.current = true;
    setStatus("sending");
    const form = e.currentTarget;
    const data = new FormData(form);
    const fail = (message: string) => {
      setStatus("error");
      setErrorMessage(message);
    };
    const done = () => {
      setStatus("sent");
      form.reset();
    };

    try {
      // Honeypot filled in: a bot. Pretend it worked without sending anything.
      if (String(data.get("website") ?? "").trim()) return done();

      // Prefer the backend's Gmail integration. If it isn't configured -- or
      // the backend itself is down or erroring -- fall back to Web3Forms so a
      // visitor's message still gets through. (Errors about the input, or
      // rate limiting, are shown instead: retrying elsewhere wouldn't help.)
      if ((await getIntegrations()).gmail?.configured) {
        try {
          await sendContact({
            name: String(data.get("name") ?? ""),
            email: String(data.get("email") ?? ""),
            message: String(data.get("message") ?? ""),
            website: "",
          });
          return done();
        } catch (err) {
          if (!(err instanceof ApiError) || !err.isServerFailure) {
            return fail(err instanceof ApiError ? err.message : "Something went wrong sending that.");
          }
          console.warn("Gmail contact send failed; falling back to Web3Forms.", err);
        }
      }

      await sendViaWeb3Forms(data);
      done();
    } catch (err) {
      fail(err instanceof Error ? err.message : "Something went wrong sending that.");
    } finally {
      inFlight.current = false;
    }
  }

  const inputStyle: CSSProperties = {
    background: "var(--color-bg)",
    border: "1px solid var(--color-border)",
    padding: "10px 12px",
    color: "var(--color-text)",
    fontFamily: "var(--font-body)",
    fontSize: 14,
    width: "100%",
  };

  if (status === "sent") {
    return (
      <div
        ref={sentRef}
        tabIndex={-1}
        role="status"
        className="p-6 border text-sm outline-none flex items-start gap-2.5"
        style={{ borderColor: "var(--color-border)", color: "var(--color-text)" }}
      >
        <Check size={16} style={{ color: "var(--color-success)", flexShrink: 0, marginTop: 2 }} />
        <span>Thanks, your message was sent. I'll get back to you soon.</span>
      </div>
    );
  }

  return (
    <form onSubmit={handleSubmit} className="flex flex-col gap-3 max-w-md">
      <label htmlFor="contact-name" className="text-sm -mb-1">Name</label>
      <input id="contact-name" type="text" name="name" autoComplete="name" required style={inputStyle} />
      <label htmlFor="contact-email" className="text-sm -mb-1">Email</label>
      <input id="contact-email" type="email" name="email" autoComplete="email" required style={inputStyle} />
      <label htmlFor="contact-message" className="text-sm -mb-1">Message</label>
      <textarea id="contact-message" name="message" required rows={4} maxLength={5000} style={{ ...inputStyle, resize: "vertical" }} />
      {/* Honeypot: hidden from people and screen readers; bots fill it in and the backend drops their message. */}
      <input
        type="text"
        name="website"
        tabIndex={-1}
        autoComplete="off"
        aria-hidden="true"
        style={{ position: "absolute", left: "-10000px", width: 1, height: 1, overflow: "hidden" }}
      />
      <button
        type="submit"
        disabled={status === "sending"}
        className="px-5 py-2.5 mt-1 font-semibold text-sm w-fit"
        style={{
          background: "var(--color-text)",
          color: "var(--color-bg)",
          opacity: status === "sending" ? 0.6 : 1,
          cursor: status === "sending" ? "default" : "pointer",
          border: "none",
        }}
      >
        {status === "sending" ? "Sending…" : "Send message"}
      </button>
      {status === "error" && (
        <p className="text-xs" role="alert" style={{ color: "var(--color-error)" }}>
          {errorMessage}
        </p>
      )}
    </form>
  );
}

// Live renders of frames from a Figma file, via the backend's Figma
// integration. Renders nothing until that integration is configured.
function DesignShowcase() {
  const integrations = useIntegrations();
  const enabled = !!integrations?.figma?.configured;
  const [images, setImages] = useState<FigmaImage[]>([]);
  const [error, setError] = useState("");

  useEffect(() => {
    if (!enabled) return;
    fetchFigmaImages()
      .then((d) => setImages(d.images))
      .catch((err) => setError(err instanceof ApiError ? err.message : "Couldn't load designs."));
  }, [enabled]);

  if (!enabled || (!images.length && !error)) return null;

  return (
    <Section id="design" title="Designed in Figma">
      {error ? (
        <p className="text-sm" style={{ color: "var(--color-muted)" }}>
          {error}
        </p>
      ) : (
        <div className="grid grid-cols-1 md:grid-cols-2 gap-6">
          {images.map((img) => (
            <figure key={img.id} style={{ border: "1px solid var(--color-border)" }}>
              <img src={img.url} alt={img.name} loading="lazy" className="w-full h-auto block" />
              <figcaption
                className="px-4 py-3 text-xs border-t"
                style={{ borderColor: "var(--color-border)", color: "var(--color-muted)", fontFamily: "var(--font-mono)" }}
              >
                {img.name}
              </figcaption>
            </figure>
          ))}
        </div>
      )}
    </Section>
  );
}

// Wraps each integration-driven section: if one throws while rendering
// (say, the backend's data changed shape), that section disappears instead
// of React unmounting the entire page.
class OptionalSection extends Component<{ name: string; children: ReactNode }, { failed: boolean }> {
  state = { failed: false };

  static getDerivedStateFromError() {
    return { failed: true };
  }

  componentDidCatch(error: unknown) {
    console.warn(`The ${this.props.name} section failed to render and was hidden.`, error);
  }

  render() {
    return this.state.failed ? null : this.props.children;
  }
}

const compact = new Intl.NumberFormat("en", { notation: "compact", maximumFractionDigits: 1 });

// Live GitHub stats via the backend's GitHub integration (cached ~10 min).
// Renders nothing until that integration is configured and has loaded.
function GitHubSection() {
  const integrations = useIntegrations();
  const enabled = !!integrations?.github?.configured;
  const [stats, setStats] = useState<GitHubStats | null>(null);

  useEffect(() => {
    if (!enabled) return;
    // A failed load just leaves the section hidden; stats are a nice-to-have.
    fetchGitHubStats().then(setStats).catch(() => {});
  }, [enabled]);

  if (!stats) return null;

  const tiles = [
    { label: "Public repos", value: stats.totals.public_repos },
    { label: "Stars earned", value: stats.totals.stars },
    { label: "Followers", value: stats.totals.followers },
    ...(stats.totals.contributions_last_year != null
      ? [{ label: "Contributions this year", value: stats.totals.contributions_last_year }]
      : []),
  ];

  return (
    <Section
        id="github"
        title="My GitHub"
        aside={
          <a
            href={stats.profile.html_url}
            target="_blank"
            rel="noopener noreferrer"
            className="inline-flex items-center gap-1.5 text-sm w-fit"
            style={{ color: "var(--color-muted)", fontFamily: "var(--font-mono)" }}
          >
            github.com/{stats.profile.login} <ArrowUpRight size={13} />
          </a>
        }
      >
      <div
        className={`grid grid-cols-2 ${tiles.length > 3 ? "sm:grid-cols-4" : "sm:grid-cols-3"} mb-12`}
        style={{ borderTop: "1px solid var(--color-border)" }}
      >
        {tiles.map((t, i) => (
          <div
            key={t.label}
            className={`py-6 border-b sm:border-b-0 ${i > 0 ? "sm:pl-6" : ""} ${i < tiles.length - 1 ? "sm:pr-6 sm:border-r" : ""}`}
            style={{ borderColor: "var(--color-border)" }}
          >
            <div className="text-xs mb-2" style={{ color: "var(--color-muted)" }}>
              {t.label}
            </div>
            <div
              className="text-3xl font-black"
              style={{ color: "var(--color-text)", fontFamily: "var(--font-display)" }}
              title={t.value.toLocaleString()}
            >
              {compact.format(t.value)}
            </div>
          </div>
        ))}
      </div>

      {stats.languages.length > 0 && (
        <p className="text-sm mb-10" style={{ color: "var(--color-muted)" }}>
          Most used:{" "}
          {stats.languages.map((l, i) => (
            <span key={l.name}>
              {i > 0 && " · "}
              <span style={{ color: "var(--color-text)" }}>{l.name}</span> ({l.repos} {l.repos === 1 ? "repo" : "repos"})
            </span>
          ))}
        </p>
      )}

      <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
        {stats.featured.map((r) => (
          <a
            key={r.name}
            href={r.url}
            target="_blank"
            rel="noopener noreferrer"
            className="border p-5 flex flex-col gap-2 transition-colors"
            style={{ borderColor: "var(--color-border)" }}
            onMouseEnter={(e) => ((e.currentTarget as HTMLElement).style.borderColor = "var(--color-border-bright)")}
            onMouseLeave={(e) => ((e.currentTarget as HTMLElement).style.borderColor = "var(--color-border)")}
          >
            <div className="text-sm font-semibold" style={{ color: "var(--color-text)", fontFamily: "var(--font-mono)" }}>
              {r.name}
            </div>
            {r.description && (
              <div className="text-sm leading-relaxed" style={{ color: "var(--color-muted)" }}>
                {r.description}
              </div>
            )}
            <div className="text-xs flex items-center gap-4 mt-auto pt-2" style={{ color: "var(--color-muted)", fontFamily: "var(--font-mono)" }}>
              {r.language && <span>{r.language}</span>}
              <span className="inline-flex items-center gap-1">
                <Star size={12} /> {compact.format(r.stars)}
              </span>
              {r.forks > 0 && (
                <span className="inline-flex items-center gap-1">
                  <GitBranch size={12} /> {compact.format(r.forks)}
                </span>
              )}
              {r.pushed_at && <span>updated {new Date(r.pushed_at).toLocaleDateString(undefined, { month: "short", year: "numeric" })}</span>}
            </div>
          </a>
        ))}
      </div>
    </Section>
  );
}

// Calendly booking page embedded inline. No API call involved; the URL
// comes from the backend's config so it can change without a rebuild.
function BookingSection() {
  const url = useIntegrations()?.calendly?.url;
  if (!url) return null;
  return (
    <Section id="book" title="Book a call">
      <div style={{ border: "1px solid var(--color-border)" }}>
        <iframe
          src={calendlyEmbedUrl(url)}
          title="Book a meeting on Calendly"
          loading="lazy"
          className="w-full block"
          style={{ height: 720, border: "none" }}
        />
      </div>
      <p className="text-xs mt-3" style={{ color: "var(--color-muted)" }}>
        Calendar not loading?{" "}
        <a href={url} target="_blank" rel="noopener noreferrer" style={{ color: "var(--color-text)" }}>
          Open it on Calendly
        </a>
        .
      </p>
    </Section>
  );
}

function BookingLink() {
  if (!useIntegrations()?.calendly?.url) return null;
  return (
    <a
      href="#book"
      className="link text-sm w-fit"
    >
      Book a call
    </a>
  );
}

// Link to the resume served live from Google Drive. Shown only when the
// backend publishes a Drive file under the "resume" alias.
function ResumeLink() {
  const integrations = useIntegrations();
  if (!integrations?.drive?.files?.includes("resume")) return null;
  return (
    <a
      href={driveFileUrl("resume")}
      target="_blank"
      rel="noopener noreferrer"
      className="link text-sm w-fit"
    >
      Resume
    </a>
  );
}

export default function App() {
  return (
    <>
      <nav className="wrap flex items-center justify-between gap-4 py-5 text-sm">
        <a href="/" className="font-bold text-base" style={{ fontFamily: "var(--font-display)" }}>
          AgentBridge
        </a>
        <div className="flex items-center gap-4 sm:gap-7" style={{ color: "var(--color-muted)" }}>
          <a href="#setup" className="quiet">Setup</a>
          <a href="#contact" className="quiet">Contact</a>
          <External href={REPO} className="quiet">GitHub</External>
        </div>
      </nav>

      <main>
        <header className="wrap pt-12 md:pt-20 pb-12 md:pb-14">
          <h1
            className="text-4xl md:text-5xl font-bold leading-[1.08] max-w-3xl"
            style={{ fontFamily: "var(--font-display)", letterSpacing: "-0.02em" }}
          >
            Stop copying and pasting between Claude and ChatGPT
          </h1>
          <p className="text-base md:text-lg leading-relaxed mt-5 max-w-2xl" style={{ color: "var(--color-muted)" }}>
            AgentBridge lets them take turns on the same code. One agent writes, the next reviews, another adds tests, and
            each one reads what the others did.
          </p>
          <div className="flex flex-wrap items-center gap-x-6 gap-y-4 mt-8 text-sm">
            <External href={DASHBOARD} className="button">Open the dashboard</External>
            <a href="#setup" className="link">Run it on your computer</a>
          </div>
        </header>

        <DemoVideo />

        <Section id="how" title="How it works">
          <div className="grid md:grid-cols-[1fr_minmax(0,380px)] gap-10 md:gap-16 items-start">
            <div className="flex flex-col gap-5 leading-relaxed max-w-xl">
              <p>
                You list your agents in a file called <code>config.yaml</code>. Each has a name, a model and a role you
                write yourself. You can mix providers or give every agent the same one.
              </p>
              <p>
                Then you describe a task. The first agent gets the task and the files, makes its changes, leaves a short
                message and picks who goes next. Only one agent works at a time.
              </p>
              <p>
                If the files changed while an agent was working, its result is rejected, so newer work isn't
                overwritten.
              </p>
            </div>
            <pre className="code" tabIndex={0} aria-label="Example config.yaml">{CONFIG}</pre>
          </div>

          <figure className="mt-14 hidden md:block">
            <img
              src="/timeline.png"
              width={2000}
              height={1720}
              loading="lazy"
              className="w-full h-auto block"
              style={{ border: "1px solid var(--color-border)" }}
              alt="The dashboard timeline: the turns of three agents, each with a message, a diff of the files it changed, and who it handed off to"
            />
            <figcaption className="text-sm mt-3" style={{ color: "var(--color-muted)" }}>
              Every turn stays in the timeline, with its message and a diff of each file.
            </figcaption>
          </figure>
        </Section>

        <Section title="Before you use it">
          <div className="max-w-3xl" style={{ borderTop: "1px solid var(--color-border)" }}>
            {FACTS.map((fact) => (
              <details key={fact.q} className="fact">
                <summary>{fact.q}</summary>
                <p className="leading-relaxed pb-5 pr-8" style={{ color: "var(--color-muted)" }}>{fact.a}</p>
              </details>
            ))}
          </div>
        </Section>

        <Section id="setup" title="Run it on your computer">
          <p className="leading-relaxed max-w-2xl mb-6" style={{ color: "var(--color-muted)" }}>
            You need Python 3.11 or newer, and an API key for each paid provider you use. On macOS or Linux:
          </p>
          <pre className="code" tabIndex={0} aria-label="Setup commands">{SETUP}</pre>
          <p className="leading-relaxed max-w-2xl mt-6" style={{ color: "var(--color-muted)" }}>
            Then open <code>http://127.0.0.1:5050/app</code>. The{" "}
            <External href={`${REPO}#quick-start`} className="link">README</External> has the Windows commands and shows
            where to put your keys.
          </p>
        </Section>

        <Section id="contact" title="Contact">
          <div className="grid md:grid-cols-2 gap-10 md:gap-16 items-start">
            <ContactForm />
            <div className="flex flex-col gap-3 leading-relaxed" style={{ color: "var(--color-muted)" }}>
              <p>
                Found a bug or missing something? <External href={`${REPO}/issues`} className="link">Open an issue on GitHub</External>.
                For anything else, use the form.
              </p>
              <OptionalSection name="ResumeLink">
                <ResumeLink />
              </OptionalSection>
              <OptionalSection name="BookingLink">
                <BookingLink />
              </OptionalSection>
            </div>
          </div>
        </Section>

        {/* Integration-driven sections. They appear only once the backend
            reports them configured, so they sit below Contact: loading late
            can't push the contact form down while someone is using it. */}
        <OptionalSection name="Booking">
          <BookingSection />
        </OptionalSection>
        <OptionalSection name="GitHub">
          <GitHubSection />
        </OptionalSection>
        <OptionalSection name="Design">
          <DesignShowcase />
        </OptionalSection>
      </main>

      <footer className="wrap flex flex-wrap justify-between gap-x-8 gap-y-3 text-sm mt-24 py-8" style={{ color: "var(--color-muted)" }}>
        <span>
          Built by <External href="https://www.linkedin.com/in/bryce-biyeba/" className="link">Bryce Biyeba</External>
        </span>
        <External href={`${REPO}/blob/main/LICENSE`} className="quiet">MIT license</External>
      </footer>
      <Analytics />
    </>
  );
}

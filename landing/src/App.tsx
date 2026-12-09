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
import { AlertCircle, ArrowRight, ArrowUpRight, Calendar, Check, Close, Download, GitBranch, Menu, Star } from "./icons";

const AGENTS = [
  { id: "claude", name: "Claude", vendor: "Anthropic", model: "claude-sonnet-5", color: "var(--color-claude)", mark: "◆" },
  { id: "gpt", name: "ChatGPT", vendor: "OpenAI", model: "gpt-5", color: "var(--color-chatgpt)", mark: "●" },
  { id: "llama", name: "Llama 3", vendor: "Ollama · Local", model: "llama3", color: "var(--color-llama)", mark: "▲" },
];

const NAV_ITEMS = [
  { label: "Features", href: "#features" },
  { label: "Agents", href: "#agents" },
  { label: "Workflow", href: "#workflow" },
  { label: "Contact", href: "#contact" },
  { label: "Docs", href: "https://github.com/bbbiyeba/AgentBridge#readme", external: true },
];

const FEATURES = [
  {
    title: "Turn-based agent scheduling",
    body: "Define which agents run, in which order, and when they hand off. Agents read each other's output — no copy-pasting between tabs.",
  },
  {
    title: "Runs entirely on your machine",
    body: "No cloud orchestration layer. Your code never leaves your filesystem. Ollama models run air-gapped; remote models go direct to their APIs.",
  },
  {
    title: "One codebase, all agents",
    body: "Every agent reads and writes the same workspace/ directory and a shared mailboard.json ledger. Changes one agent makes are visible to the next immediately.",
  },
  {
    title: "Mix models by task type",
    body: "Route architecture decisions to Claude, boilerplate to a fast local model, and code review to ChatGPT. Combine strengths across vendors.",
  },
];

function FeatureList() {
  return (
    <div style={{ borderTop: "1px solid var(--color-border)" }}>
      {FEATURES.map((f, i) => (
        <div
          key={f.title}
          className="grid gap-4 sm:gap-6 py-7 border-b"
          style={{ borderColor: "var(--color-border)", gridTemplateColumns: "44px 1fr" }}
        >
          <span className="font-black" style={{ fontFamily: "var(--font-display)", color: "var(--color-accent)", fontSize: 15 }}>
            {String(i + 1).padStart(2, "0")}
          </span>
          <div>
            <h3 className="text-lg font-semibold mb-2" style={{ fontFamily: "var(--font-display)", color: "var(--color-text)" }}>
              {f.title}
            </h3>
            <p className="text-sm leading-relaxed max-w-xl" style={{ color: "var(--color-muted)" }}>
              {f.body}
            </p>
          </div>
        </div>
      ))}
    </div>
  );
}

// The real agent roles from config.example.yaml (role prompts trimmed -- see
// the repo for the full version). Shown as an actual figure instead of a
// scripted, looping demo of a terminal that doesn't exist anywhere else.
const CONFIG_AGENTS = [
  { name: "architect", provider: "anthropic", model: "claude-sonnet-5" },
  { name: "reviewer", provider: "openai", model: "gpt-5" },
  { name: "tester", provider: "ollama", model: "llama3" },
];

function ConfigLine({ indent, k, v, dash }: { indent: number; k: string; v: string; dash?: boolean }) {
  return (
    <div style={{ paddingLeft: indent * 16 }}>
      {dash && <span style={{ color: "var(--color-muted)" }}>- </span>}
      <span style={{ color: "var(--color-accent)" }}>{k}</span>
      <span style={{ color: "var(--color-muted)" }}>: </span>
      <span>{v}</span>
    </div>
  );
}

function ConfigFigure() {
  return (
    <div>
      <div style={{ border: "1px solid var(--color-border)" }}>
        <div
          className="flex items-center justify-between px-5 py-3 text-xs border-b"
          style={{ borderColor: "var(--color-border)", color: "var(--color-muted)", fontFamily: "var(--font-mono)" }}
        >
          <span>FIG. 1 — config.yaml</span>
          <span>agentbridge</span>
        </div>
        <div className="p-5 text-xs leading-7 overflow-auto" style={{ fontFamily: "var(--font-mono)", color: "var(--color-text)" }}>
          <div>agents:</div>
          {CONFIG_AGENTS.map((a) => (
            <div key={a.name}>
              <ConfigLine indent={1} k="name" v={a.name} dash />
              <ConfigLine indent={2} k="provider" v={a.provider} />
              <ConfigLine indent={2} k="model" v={a.model} />
            </div>
          ))}
        </div>
      </div>
      <div className="mt-3 text-xs" style={{ fontFamily: "var(--font-mono)", color: "var(--color-muted)" }}>
        real shape, trimmed — see config.example.yaml in the repo for role prompts
      </div>
    </div>
  );
}

// Every major section shares this anatomy: a numbered label running down
// the left margin (hidden on mobile, where it moves inline above the
// heading instead) and a hairline rule closing the section off.
function Section({ index, label, id, children }: { index: string; label: string; id?: string; children: ReactNode }) {
  return (
    <section id={id} className="border-t" style={{ borderColor: "var(--color-border)" }}>
      <div className="max-w-6xl mx-auto grid grid-cols-1 md:grid-cols-[72px_1fr]">
        <div className="hidden md:flex items-start justify-center pt-20" style={{ borderRight: "1px solid var(--color-border)" }}>
          <span
            className="vertical-label text-[11px] uppercase whitespace-nowrap"
            style={{ fontFamily: "var(--font-mono)", color: "var(--color-muted)", letterSpacing: "0.1em" }}
          >
            {index} — {label}
          </span>
        </div>
        <div className="px-6 md:px-12 py-16 md:py-24">
          <div
            className="md:hidden text-[11px] uppercase mb-6"
            style={{ fontFamily: "var(--font-mono)", color: "var(--color-muted)", letterSpacing: "0.1em" }}
          >
            {index} — {label}
          </div>
          {children}
        </div>
      </div>
    </section>
  );
}

function Heading({ title, aside }: { title: string; aside?: ReactNode }) {
  return (
    <div className="flex flex-col md:flex-row md:items-end justify-between gap-6 mb-10 md:mb-12">
      <h2
        className="text-3xl md:text-4xl font-black tracking-tight"
        style={{ fontFamily: "var(--font-display)", color: "var(--color-text)", letterSpacing: "-0.02em" }}
      >
        {title}
      </h2>
      {aside}
    </div>
  );
}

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
        <span>Thanks — that's sent. I'll get back to you soon.</span>
      </div>
    );
  }

  return (
    <form onSubmit={handleSubmit} className="flex flex-col gap-3 max-w-md">
      {/* Visually hidden labels: placeholders vanish while typing and aren't
          reliably announced by screen readers. */}
      <label htmlFor="contact-name" className="sr-only">Name</label>
      <input id="contact-name" type="text" name="name" autoComplete="name" placeholder="First and Last Name" required style={inputStyle} />
      <label htmlFor="contact-email" className="sr-only">Email</label>
      <input id="contact-email" type="email" name="email" autoComplete="email" placeholder="Email" required style={inputStyle} />
      <label htmlFor="contact-message" className="sr-only">Message</label>
      <textarea id="contact-message" name="message" placeholder="What's up?" required rows={4} maxLength={5000} style={{ ...inputStyle, resize: "vertical" }} />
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
        className="inline-flex items-center gap-2 px-5 py-2.5 font-semibold text-xs uppercase tracking-wider transition-opacity w-fit"
        style={{
          background: "var(--color-text)",
          color: "var(--color-bg)",
          fontFamily: "var(--font-display)",
          opacity: status === "sending" ? 0.6 : 1,
          cursor: status === "sending" ? "default" : "pointer",
          border: "none",
        }}
      >
        {status === "sending" ? "Sending..." : "Send message"}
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
    <Section index="08" label="DESIGNED IN FIGMA" id="design">
      <Heading title="Designed in Figma" />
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
    <Section index="07" label="BUILT IN THE OPEN" id="github">
      <Heading
        title="Built in the open"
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
      />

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
    <Section index="06" label="BOOK A CALL" id="book">
      <Heading title="Grab a slot on my calendar" />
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
      className="inline-flex items-center gap-2 text-sm w-fit"
      style={{ color: "var(--color-muted)", fontFamily: "var(--font-body)" }}
      onMouseEnter={(e) => ((e.currentTarget as HTMLElement).style.color = "var(--color-text)")}
      onMouseLeave={(e) => ((e.currentTarget as HTMLElement).style.color = "var(--color-muted)")}
    >
      <Calendar size={15} style={{ color: "var(--color-accent)" }} /> Book a call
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
      className="inline-flex items-center gap-2 text-sm w-fit"
      style={{ color: "var(--color-muted)", fontFamily: "var(--font-body)" }}
      onMouseEnter={(e) => ((e.currentTarget as HTMLElement).style.color = "var(--color-text)")}
      onMouseLeave={(e) => ((e.currentTarget as HTMLElement).style.color = "var(--color-muted)")}
    >
      <Download size={15} style={{ color: "var(--color-accent)" }} /> Resume
    </a>
  );
}

// Rotates which agent reads as "active" every 2.2s -- a small sign of life,
// not a demo. Off entirely under prefers-reduced-motion, in which case the
// roster just lists all three with no highlight.
function AgentRoster() {
  const [active, setActive] = useState<number | null>(null);

  useEffect(() => {
    if (window.matchMedia("(prefers-reduced-motion: reduce)").matches) return;
    setActive(0);
    const id = setInterval(() => setActive((a) => ((a ?? 0) + 1) % AGENTS.length), 2200);
    return () => clearInterval(id);
  }, []);

  return (
    <div style={{ borderTop: "1px solid var(--color-border)" }}>
      {AGENTS.map((agent, i) => {
        const isActive = active === i;
        return (
          <div
            key={agent.id}
            className="flex items-center justify-between gap-6 py-5 border-b transition-colors duration-300"
            style={{
              borderColor: "var(--color-border)",
              borderLeft: `2px solid ${isActive ? agent.color : "transparent"}`,
              paddingLeft: isActive ? 18 : 20,
            }}
          >
            <div className="flex items-center gap-4">
              <span style={{ fontFamily: "var(--font-mono)", color: agent.color, fontSize: 16 }}>{agent.mark}</span>
              <div>
                <div className="font-semibold text-sm" style={{ fontFamily: "var(--font-display)", color: "var(--color-text)" }}>
                  {agent.name}
                </div>
                <div className="text-xs mt-0.5" style={{ color: "var(--color-muted)" }}>
                  {agent.vendor}
                </div>
              </div>
            </div>
            <div className="flex items-center gap-4">
              <span className="text-xs" style={{ fontFamily: "var(--font-mono)", color: "var(--color-muted)" }}>
                {agent.model}
              </span>
              <span
                className="text-xs hidden sm:inline"
                style={{ fontFamily: "var(--font-mono)", color: isActive ? agent.color : "var(--color-border-bright)" }}
              >
                {isActive ? "active" : "ready"}
              </span>
            </div>
          </div>
        );
      })}
    </div>
  );
}

export default function App() {
  const [menuOpen, setMenuOpen] = useState(false);

  return (
    <div style={{ background: "var(--color-bg)", minHeight: "100vh" }}>
      {/* Nav */}
      <nav
        className="sticky top-0 z-50 flex items-center justify-between px-6 md:px-12 py-4 border-b"
        style={{ background: "var(--color-bg)", borderColor: "var(--color-border)" }}
      >
        <div className="flex items-center gap-2.5">
          <div style={{ width: 14, height: 14, background: "var(--color-accent)", clipPath: "polygon(50% 0, 100% 100%, 0 100%)" }} />
          <span
            className="font-black text-sm"
            style={{ fontFamily: "var(--font-display)", color: "var(--color-text)", letterSpacing: "0.01em" }}
          >
            AgentBridge
          </span>
        </div>

        <div className="hidden md:flex items-center gap-8">
          {NAV_ITEMS.map((item) => (
            <a
              key={item.label}
              href={item.href}
              target={item.external ? "_blank" : undefined}
              rel={item.external ? "noopener noreferrer" : undefined}
              className="text-xs uppercase transition-colors duration-200"
              style={{ color: "var(--color-muted)", fontFamily: "var(--font-body)", letterSpacing: "0.08em" }}
              onMouseEnter={(e) => ((e.target as HTMLElement).style.color = "var(--color-text)")}
              onMouseLeave={(e) => ((e.target as HTMLElement).style.color = "var(--color-muted)")}
            >
              {item.label}
            </a>
          ))}
        </div>

        <div className="flex items-center gap-3">
          <a
            href="https://github.com/bbbiyeba/AgentBridge"
            target="_blank"
            rel="noopener noreferrer"
            className="hidden md:inline-flex items-center gap-1.5 text-xs uppercase px-3 py-1.5 border transition-colors"
            style={{ fontFamily: "var(--font-mono)", color: "var(--color-muted)", borderColor: "var(--color-border)", letterSpacing: "0.06em" }}
          >
            GitHub <ArrowUpRight size={12} />
          </a>
          <button
            className="md:hidden"
            onClick={() => setMenuOpen(!menuOpen)}
            style={{ color: "var(--color-text)" }}
            aria-label={menuOpen ? "Close menu" : "Open menu"}
            aria-expanded={menuOpen}
            aria-controls="mobile-menu"
          >
            {menuOpen ? <Close size={20} /> : <Menu size={20} />}
          </button>
        </div>
      </nav>

      {menuOpen && (
        <div
          id="mobile-menu"
          className="md:hidden border-b px-6 py-4 flex flex-col gap-4"
          style={{ background: "var(--color-surface)", borderColor: "var(--color-border)" }}
        >
          {NAV_ITEMS.map((item) => (
            <a
              key={item.label}
              href={item.href}
              target={item.external ? "_blank" : undefined}
              rel={item.external ? "noopener noreferrer" : undefined}
              className="text-sm uppercase"
              style={{ color: "var(--color-muted)", letterSpacing: "0.06em" }}
              onClick={() => setMenuOpen(false)}
            >
              {item.label}
            </a>
          ))}
        </div>
      )}

      {/* Hero */}
      <header className="border-b" style={{ borderColor: "var(--color-border)" }}>
        <div className="max-w-6xl mx-auto grid grid-cols-1 md:grid-cols-[72px_1fr] pt-16 md:pt-24 pb-14 md:pb-20 px-6 md:px-12">
          <div className="hidden md:block text-xs" style={{ fontFamily: "var(--font-mono)", color: "var(--color-muted)" }}>
            N°1
          </div>
          <div className="max-w-3xl">
            <div
              className="inline-flex items-center gap-2.5 text-xs mb-7 uppercase"
              style={{ fontFamily: "var(--font-mono)", color: "var(--color-muted)", letterSpacing: "0.1em" }}
            >
              <span style={{ width: 14, height: 1, background: "var(--color-accent)" }} />
              Local-first multi-agent orchestration
            </div>

            <h1
              className="text-4xl md:text-6xl lg:text-7xl font-black leading-[0.98] mb-6"
              style={{ fontFamily: "var(--font-display)", color: "var(--color-text)", letterSpacing: "-0.025em" }}
            >
              Multiple AI agents.
              <br />
              <span style={{ color: "var(--color-accent)" }}>One codebase.</span>
            </h1>

            <p className="text-base md:text-lg leading-relaxed mb-9 max-w-xl" style={{ color: "var(--color-muted)" }}>
              Claude, ChatGPT, and local Ollama models take turns working on your project — reading each other's changes, no copy-pasting. Runs entirely on your machine.
            </p>

            <div className="inline-flex border w-fit" style={{ borderColor: "var(--color-border)" }}>
              <a
                href="https://agent-bridge-one.vercel.app/app"
                target="_blank"
                rel="noopener noreferrer"
                className="inline-flex items-center gap-2 px-5 md:px-6 py-3 text-xs md:text-sm font-semibold uppercase border-r transition-opacity"
                style={{
                  background: "var(--color-text)",
                  color: "var(--color-bg)",
                  fontFamily: "var(--font-display)",
                  borderColor: "var(--color-border)",
                  letterSpacing: "0.05em",
                }}
                onMouseEnter={(e) => ((e.currentTarget as HTMLElement).style.opacity = "0.88")}
                onMouseLeave={(e) => ((e.currentTarget as HTMLElement).style.opacity = "1")}
              >
                See it in action <ArrowRight size={14} />
              </a>
              <a
                href="https://github.com/bbbiyeba/AgentBridge#readme"
                target="_blank"
                rel="noopener noreferrer"
                className="inline-flex items-center gap-2 px-5 md:px-6 py-3 text-xs md:text-sm font-semibold uppercase transition-colors"
                style={{ color: "var(--color-muted)", fontFamily: "var(--font-display)", letterSpacing: "0.05em" }}
                onMouseEnter={(e) => ((e.currentTarget as HTMLElement).style.color = "var(--color-text)")}
                onMouseLeave={(e) => ((e.currentTarget as HTMLElement).style.color = "var(--color-muted)")}
              >
                Read the docs
              </a>
            </div>
          </div>
        </div>

        <div
          className="max-w-6xl mx-auto grid grid-cols-1 sm:grid-cols-3 px-6 md:px-12"
          style={{ borderTop: "1px solid var(--color-border)" }}
        >
          {AGENTS.map((a, i) => (
            <div
              key={a.id}
              className={`py-5 border-b sm:border-b-0 ${i > 0 ? "sm:pl-6" : ""} ${i < AGENTS.length - 1 ? "sm:pr-6 sm:border-r" : ""}`}
              style={{ borderColor: "var(--color-border)" }}
            >
              <div className="text-xs uppercase" style={{ color: "var(--color-muted)", fontFamily: "var(--font-mono)", letterSpacing: "0.1em" }}>
                {a.name}
              </div>
              <div className="text-sm mt-1.5" style={{ fontFamily: "var(--font-mono)", color: "var(--color-text)" }}>
                {a.model}
              </div>
            </div>
          ))}
        </div>
      </header>

      {/* Features */}
      <Section index="01" label="WHAT IT DOES" id="features">
        <Heading title="Four ideas, one tool" />
        <FeatureList />
      </Section>

      {/* Agents roster */}
      <Section index="02" label="CONNECTED AGENTS" id="agents">
        <Heading
          title="Mix any model, any vendor"
          aside={
            <p className="text-sm max-w-xs leading-relaxed" style={{ color: "var(--color-muted)" }}>
              Connect Claude, ChatGPT, or any Ollama model. Add an agent by naming it, its provider, and a model in config.yaml.
            </p>
          }
        />
        <AgentRoster />
      </Section>

      {/* Workflow */}
      <Section index="03" label="THE PIPELINE" id="workflow">
        <Heading title="One YAML file, one pipeline" />
        <div className="grid md:grid-cols-2 gap-12 md:gap-16 items-start">
          <div>
            <p className="text-sm leading-relaxed mb-8" style={{ color: "var(--color-muted)" }}>
              Define a pipeline in a single YAML file. AgentBridge drives each agent in sequence, passing working directory state and the prior agent's output as context. No wrappers, no abstractions — just your code and the models.
            </p>
            <div style={{ borderTop: "1px solid var(--color-border)" }}>
              {[
                { step: "01", label: "Write config.yaml", detail: "Define each agent's name, provider, model, and role prompt" },
                { step: "02", label: "Run python -m agentbridge run", detail: "Runs each agent in turn against your workspace" },
                { step: "03", label: "Review the diff", detail: "Each agent's changes committed atomically" },
              ].map((s) => (
                <div key={s.step} className="flex items-start gap-4 py-5 border-b" style={{ borderColor: "var(--color-border)" }}>
                  <span className="text-xs pt-0.5" style={{ fontFamily: "var(--font-mono)", color: "var(--color-accent)" }}>
                    {s.step}
                  </span>
                  <div>
                    <div className="text-sm font-medium mb-0.5" style={{ fontFamily: "var(--font-display)", color: "var(--color-text)" }}>
                      {s.label}
                    </div>
                    <div className="text-xs" style={{ color: "var(--color-muted)" }}>
                      {s.detail}
                    </div>
                  </div>
                </div>
              ))}
            </div>
          </div>

          <ConfigFigure />
        </div>
      </Section>

      {/* CTA */}
      <Section index="04" label="GET STARTED">
        <Heading title="Start orchestrating in minutes" />
        <div className="p-8 md:p-12" style={{ border: "1px solid var(--color-border)" }}>
          <p className="text-sm leading-relaxed mb-8 max-w-xl" style={{ color: "var(--color-muted)" }}>
            Needs Python 3.11+. Bring your own Anthropic/OpenAI keys, or use Ollama with no keys at all.
          </p>

          <div
            className="flex flex-col gap-1.5 px-5 py-3.5 mb-8 w-fit"
            style={{ background: "var(--color-bg)", border: "1px solid var(--color-border)", fontFamily: "var(--font-mono)", fontSize: 13 }}
          >
            <div><span style={{ color: "var(--color-accent)" }}>$</span> <span style={{ color: "var(--color-text)" }}>git clone https://github.com/bbbiyeba/AgentBridge.git</span></div>
            <div><span style={{ color: "var(--color-accent)" }}>$</span> <span style={{ color: "var(--color-text)" }}>pip install -r requirements.txt</span></div>
            <div><span style={{ color: "var(--color-accent)" }}>$</span> <span style={{ color: "var(--color-text)" }}>python -m agentbridge web</span></div>
          </div>

          <div className="inline-flex border w-fit" style={{ borderColor: "var(--color-border)" }}>
            <a
              href="https://github.com/bbbiyeba/AgentBridge#readme"
              target="_blank"
              rel="noopener noreferrer"
              className="inline-flex items-center gap-2 px-5 py-2.5 text-xs font-semibold uppercase border-r transition-opacity"
              style={{ background: "var(--color-text)", color: "var(--color-bg)", fontFamily: "var(--font-display)", borderColor: "var(--color-border)", letterSpacing: "0.05em" }}
              onMouseEnter={(e) => ((e.currentTarget as HTMLElement).style.opacity = "0.88")}
              onMouseLeave={(e) => ((e.currentTarget as HTMLElement).style.opacity = "1")}
            >
              Read the docs <ArrowRight size={13} />
            </a>
            <a
              href="https://github.com/bbbiyeba/AgentBridge"
              target="_blank"
              rel="noopener noreferrer"
              className="inline-flex items-center gap-2 px-5 py-2.5 text-xs font-semibold uppercase transition-colors"
              style={{ color: "var(--color-muted)", fontFamily: "var(--font-display)", letterSpacing: "0.05em" }}
              onMouseEnter={(e) => ((e.currentTarget as HTMLElement).style.color = "var(--color-text)")}
              onMouseLeave={(e) => ((e.currentTarget as HTMLElement).style.color = "var(--color-muted)")}
            >
              View on GitHub
            </a>
          </div>
        </div>
      </Section>

      {/* Contact */}
      <Section index="05" label="GET IN TOUCH" id="contact">
        <Heading title="Questions, bugs, or ideas?" />
        <p className="text-sm leading-relaxed mb-10 max-w-md" style={{ color: "var(--color-muted)" }}>
          Send a message directly, or open an issue on GitHub if it's a bug or feature request.
        </p>
        <div className="grid md:grid-cols-2 gap-12 items-start">
          <ContactForm />
          <div className="flex flex-col gap-3">
            <a
              href="https://github.com/bbbiyeba"
              target="_blank"
              rel="noopener noreferrer"
              className="inline-flex items-center gap-2 text-sm w-fit"
              style={{ color: "var(--color-muted)", fontFamily: "var(--font-body)" }}
              onMouseEnter={(e) => ((e.currentTarget as HTMLElement).style.color = "var(--color-text)")}
              onMouseLeave={(e) => ((e.currentTarget as HTMLElement).style.color = "var(--color-muted)")}
            >
              <ArrowUpRight size={15} style={{ color: "var(--color-accent)" }} /> github.com/bbbiyeba
            </a>
            <a
              href="https://www.linkedin.com/in/bryce-biyeba/"
              target="_blank"
              rel="noopener noreferrer"
              className="inline-flex items-center gap-2 text-sm w-fit"
              style={{ color: "var(--color-muted)", fontFamily: "var(--font-body)" }}
              onMouseEnter={(e) => ((e.currentTarget as HTMLElement).style.color = "var(--color-text)")}
              onMouseLeave={(e) => ((e.currentTarget as HTMLElement).style.color = "var(--color-muted)")}
            >
              <ArrowUpRight size={15} style={{ color: "var(--color-accent)" }} /> linkedin.com/in/bryce-biyeba
            </a>
            <a
              href="https://github.com/bbbiyeba/AgentBridge/issues"
              target="_blank"
              rel="noopener noreferrer"
              className="inline-flex items-center gap-2 text-sm w-fit"
              style={{ color: "var(--color-muted)", fontFamily: "var(--font-body)" }}
              onMouseEnter={(e) => ((e.currentTarget as HTMLElement).style.color = "var(--color-text)")}
              onMouseLeave={(e) => ((e.currentTarget as HTMLElement).style.color = "var(--color-muted)")}
            >
              <AlertCircle size={15} style={{ color: "var(--color-accent)" }} /> Report an issue
            </a>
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

      {/* Footer */}
      <footer className="border-t px-6 md:px-12 py-8" style={{ borderColor: "var(--color-border)" }}>
        <div className="max-w-6xl mx-auto flex flex-col md:flex-row items-start md:items-center justify-between gap-4">
          <div className="flex items-center gap-2.5">
            <div style={{ width: 10, height: 10, background: "var(--color-accent)", clipPath: "polygon(50% 0, 100% 100%, 0 100%)" }} />
            <span className="text-xs" style={{ fontFamily: "var(--font-body)", color: "var(--color-muted)" }}>
              Built by{" "}
              <a
                href="https://www.linkedin.com/in/bryce-biyeba/"
                target="_blank"
                rel="noopener noreferrer"
                className="font-semibold transition-colors hover:text-[var(--color-text)]"
                style={{ color: "var(--color-muted)" }}
              >
                Bryce Biyeba
              </a>
            </span>
          </div>
          <div className="flex items-center gap-6 text-xs uppercase" style={{ color: "var(--color-muted)", fontFamily: "var(--font-mono)", letterSpacing: "0.06em" }}>
            <a href="https://github.com/bbbiyeba/AgentBridge#readme" target="_blank" rel="noopener noreferrer" className="transition-colors hover:text-[var(--color-text)]">docs</a>
            <a href="https://github.com/bbbiyeba/AgentBridge" target="_blank" rel="noopener noreferrer" className="transition-colors hover:text-[var(--color-text)]">github</a>
            <a href="https://agent-bridge-one.vercel.app/app" target="_blank" rel="noopener noreferrer" className="transition-colors hover:text-[var(--color-text)]">dashboard</a>
            <a href="https://www.linkedin.com/in/bryce-biyeba/" target="_blank" rel="noopener noreferrer" className="transition-colors hover:text-[var(--color-text)]">linkedin</a>
            <a href="https://github.com/bbbiyeba/AgentBridge/blob/main/LICENSE" target="_blank" rel="noopener noreferrer" className="transition-colors hover:text-[var(--color-text)]">MIT license</a>
            <a href="#contact" className="transition-colors hover:text-[var(--color-text)]">contact</a>
          </div>
        </div>
      </footer>
      <Analytics />
    </div>
  );
}

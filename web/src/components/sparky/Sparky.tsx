"use client";

import { AnimatePresence, motion } from "motion/react";
import {
  ArrowRight, ArrowUp, BarChart3, Bot, Check, Home, Mail, Newspaper, Target, UserSearch, ExternalLink, FileSpreadsheet, Hash, Megaphone, MessageSquarePlus, PanelLeft, Paperclip, Search,
  ShieldCheck, Trash2, TrendingUp, Wrench, X, Zap,
} from "lucide-react";
import Link from "next/link";
import { type ComponentType, type ReactNode, useEffect, useRef, useState } from "react";
import useSWR from "swr";
import { AiOrb } from "@/components/ui/ai-orb";
import { api, fetcher } from "@/lib/api";
import { sessionToken } from "@/lib/clerk";
import { MicButton, appendDictation } from "@/components/MicButton";
import { cn } from "@/lib/utils";
import { ART, Pixel, SPARKY } from "./pixel";
import { ContactListItem } from "@/components/contacts/shared";
import type { Contact } from "@/lib/types";
import { useRouter } from "next/navigation";

type Msg = { role: "user" | "assistant" | "tool"; content: string; tool_calls?: unknown[]; tool_call_id?: string; name?: string };
type Step = { tool: string; title: string; ok: boolean };
type Pending = { id: string; tool: string; title: string; summary: string; spends: boolean };
type Reply = { messages: Msg[]; steps: Step[]; pending: Pending | null; ran?: Step & { approved: boolean } };
type FileIn = { name: string; text: string };
type Chat = { id: string; title: string; messages: Msg[]; pending: Pending | null; activity: Record<number, Step[]>; updated: number; author?: string | null; mine?: boolean };

// Chats are saved on the server per person and per account. An admin viewing an account can also read
// (not change) everyone's Sparky chats there.
const MAX_FILE = 5 * 1024 * 1024;

const BLOCKS = [
  { icon: Megaphone, art: ART.campaign, title: "Run a campaign", text: "Pick an agent, set calling hours and retries, and start dialing.",
    prompt: "Set up a campaign: call each lead 2 times a day from different numbers for the next 3 days. Ask me which agent and which leads." },
  { icon: FileSpreadsheet, art: ART.sheet, title: "Upload a lead list", text: "Attach a spreadsheet and say which agent should call it.",
    prompt: "I'm attaching a lead list. Import it and put it in a campaign with the right agent.", attach: true },
  { icon: BarChart3, art: ART.review, title: "Review my calls", text: "What happened, who's hot, and what to change.",
    prompt: "Review my calls from the last 7 days: pickup rate, outcomes, hot leads to follow up, and what you'd change." },
  { icon: TrendingUp, art: ART.boost, title: "Boost pickup rate", text: "Spot low answer rates and fix them with more numbers and rotation.",
    prompt: "My pickup rate feels low. Check my numbers and campaigns and recommend how to get more people to answer." },
];

// The sidebar's own list: things Sparky can find, run or automate (the home-screen cards cover the basics).
const CAN_DO: { icon: ComponentType<{ className?: string }>; label: string; prompt?: string; soon?: boolean }[] = [
  { icon: UserSearch, label: "Find B2B leads",
    prompt: "Find me new B2B leads. Ask me who I'm after: job titles, industry, company size and location." },
  { icon: Target, label: "Fill a campaign",
    prompt: "Find new people who fit my ideal customer and put them in a campaign so my agent calls them. Ask me who and which campaign." },
  { icon: Bot, label: "My lead agents",
    prompt: "Show my lead agents: what each one looks for, when it runs, and who it found lately." },
  { icon: Home, label: "Property owners",
    prompt: "Find a property owner's phone number so my agent can call them. Ask me for the address." },
  { icon: Mail, label: "Email follow-ups",
    prompt: "Write follow-up emails to the leads who had good calls this week and show them to me before sending." },
  { icon: Newspaper, label: "Daily report",
    prompt: "Give me my daily report: the last 24 hours of calls, meetings booked and hot leads." },
];

const QUICK = [
  "Call everyone who didn't pick up again tomorrow from a different number",
  "Which leads are hot right now?",
  "Pause all running campaigns",
  "How many credits do I have left?",
];

/** An Excel sheet as CSV text: the server opens it (first sheet with data). */
async function readExcel(f: File): Promise<FileIn> {
  const token = await sessionToken();
  const form = new FormData();
  form.append("file", f);
  const res = await fetch("/api/sparky/files/xlsx", { method: "POST", body: form, headers: token ? { Authorization: `Bearer ${token}` } : {} });
  const body = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(typeof body.detail === "string" ? body.detail : `${f.name} couldn't be read.`);
  return { name: body.name || f.name, text: body.text || "" };
}

function persist(c: Chat) {
  if (c.mine === false) return;
  api(`/api/sparky/chats/${c.id}`, { method: "PUT", body: JSON.stringify({ title: c.title, messages: c.messages, pending: c.pending, activity: c.activity }) })
    .catch(() => { /* not saved: the chat still works for this visit */ });
}

function greeting() {
  const h = new Date().getHours();
  return h < 12 ? "Morning" : h < 18 ? "Afternoon" : "Evening";
}

/** Just enough markdown for Sparky's replies: **bold**, `code`, bullets and numbered lists, paragraphs. */
function Rich({ text }: { text: string }) {
  const inline = (s: string, key: number): ReactNode[] =>
    s.split(/(\[[^\]]+\]\((?:https?:\/\/|\/)[^)\s]+\)|https?:\/\/[^\s)\]]+|\*\*[^*]+\*\*|`[^`]+`)/g).map((part, i) => {
      const md = part.match(/^\[([^\]]+)\]\(((?:https?:\/\/|\/)[^)\s]+)\)$/);
      if (md || /^https?:\/\//.test(part)) return <LinkOut key={`${key}-${i}`} href={md ? md[2] : part} label={md?.[1].replace(/\*\*/g, "")} />;
      if (part.startsWith("**") && part.endsWith("**")) return <strong key={`${key}-${i}`} className="font-semibold text-zinc-900">{part.slice(2, -2)}</strong>;
      if (part.startsWith("`") && part.endsWith("`")) return <code key={`${key}-${i}`} className="rounded bg-zinc-100 px-1 py-0.5 text-[0.85em]">{part.slice(1, -1)}</code>;
      return part;
    });
  const blocks: ReactNode[] = [];
  let list: { ordered: boolean; items: string[] } | null = null;
  const flush = () => {
    if (!list) return;
    const Tag = list.ordered ? "ol" : "ul";
    blocks.push(
      <Tag key={blocks.length} className={cn("my-1.5 space-y-1 pl-5", list.ordered ? "list-decimal" : "list-disc marker:text-brand-500")}>
        {list.items.map((it, i) => <li key={i}>{inline(it, i)}</li>)}
      </Tag>,
    );
    list = null;
  };
  text.split("\n").forEach((line) => {
    const bullet = line.match(/^\s*[-*•]\s+(.*)$/);
    const num = line.match(/^\s*\d+[.)]\s+(.*)$/);
    if (bullet || num) {
      const ordered = !!num;
      if (list && list.ordered !== ordered) flush();
      list = list ?? { ordered, items: [] };
      list.items.push((bullet ?? num)![1]);
      return;
    }
    flush();
    if (!line.trim()) return;
    const h = line.match(/^#{1,4}\s+(.*)$/);
    blocks.push(
      h ? <p key={blocks.length} className="mt-2 font-semibold text-zinc-900">{inline(h[1], blocks.length)}</p>
        : <p key={blocks.length} className="my-1">{inline(line, blocks.length)}</p>,
    );
  });
  flush();
  return <div className="min-w-0 text-[15px] leading-relaxed text-zinc-700 [overflow-wrap:anywhere]">{blocks}</div>;
}

/** Links open in a new tab; checkout and billing links get a proper button so buying is one click. */
function LinkOut({ href, label }: { href: string; label?: string }) {
  let host = "";
  try { host = new URL(href).hostname.replace(/^www\./, ""); } catch { /* not a URL */ }
  const internal = href.startsWith("/");
  const pay = /checkout\.stripe\.com|billing\.stripe\.com|\/billing|\/phone-numbers/.test(href) || /purchase|checkout|pay|get .*number/i.test(label ?? "");
  if (pay)
    return (
      <a href={href} target={internal ? undefined : "_blank"} rel={internal ? undefined : "noopener noreferrer"}
        className="my-1 inline-flex items-center gap-1.5 rounded-lg bg-brand-600 px-3.5 py-1.5 text-sm font-medium text-white no-underline shadow-sm hover:bg-brand-700">
        {label ?? "Complete purchase"} {internal ? <ArrowRight className="h-3.5 w-3.5" /> : <ExternalLink className="h-3.5 w-3.5" />}
      </a>
    );
  return (
    <a href={href} target={internal ? undefined : "_blank"} rel={internal ? undefined : "noopener noreferrer"} className="font-medium text-brand-700 underline decoration-brand-300 underline-offset-2 hover:text-brand-800">
      {label ?? host ?? "link"}
    </a>
  );
}

export function Sparky() {
  const { data: cfg } = useSWR<{ model: string; user: string | null; org: string; scope: string; viewing_as_admin: boolean }>("/api/sparky/config", fetcher);
  const scope = cfg?.scope ?? null;
  const [chats, setChats] = useState<Chat[]>([]);
  const [chatId, setChatId] = useState<string | null>(null);
  const [input, setInput] = useState("");
  const [files, setFiles] = useState<FileIn[]>([]);
  const [busy, setBusy] = useState<false | "thinking" | "running">(false);
  const [error, setError] = useState<string | null>(null);
  // What to run again after an error: resend the last message, or repeat the approval.
  const [retry, setRetry] = useState<null | (() => void)>(null);
  const [panel, setPanel] = useState(false);
  const [query, setQuery] = useState("");
  const fileRef = useRef<HTMLInputElement>(null);
  const endRef = useRef<HTMLDivElement>(null);
  const boxRef = useRef<HTMLTextAreaElement>(null);

  useEffect(() => {
    if (!scope) return;
    try { localStorage.removeItem("sparky-chats-v1"); } catch { /* ignore */ }
    let live = true;
    setChats([]);
    setChatId(null);
    api<{ chats?: Chat[] }>("/api/sparky/chats")
      .then((out) => { if (live) setChats(Array.isArray(out?.chats) ? out.chats.map(tidyChat) : []); })
      .catch(() => { if (live) setError("Couldn't load your saved chats. New chats still work."); });
    return () => { live = false; };
  }, [scope]);
  useEffect(() => { if (!input && boxRef.current) boxRef.current.style.height = ""; }, [input]);
  const chat = chats.find((c) => c.id === chatId) ?? null;
  const visible = (chat?.messages ?? []).filter((m, i) => m.role !== "tool" && ((m.content || "").trim() || chat?.activity[i + 1]));

  useEffect(() => {
    endRef.current?.scrollIntoView({ behavior: "smooth", block: "end" });
  }, [chat?.messages.length, busy, chat?.pending]);

  const upsert = (c: Chat) =>
    setChats((prev) => {
      persist(c);
      return [c, ...prev.filter((x) => x.id !== c.id)];
    });

  async function pickFiles(list: FileList | null) {
    if (!list) return;
    const out: FileIn[] = [];
    for (const f of Array.from(list)) {
      if (f.size > MAX_FILE) { setError(`${f.name} is over 5 MB. Split it into smaller files.`); continue; }
      if (/\.(xlsx|xlsm)$/i.test(f.name)) {
        try { out.push(await readExcel(f)); } catch (e) { setError(e instanceof Error ? e.message : `${f.name} couldn't be read.`); }
        continue;
      }
      if (/\.xls$/i.test(f.name)) { setError(`${f.name} is an old Excel file. Save it as .xlsx or CSV, then attach it again.`); continue; }
      if (!/\.(csv|tsv|txt)$/i.test(f.name)) { setError(`${f.name}: attach a CSV or Excel (.xlsx) file.`); continue; }
      out.push({ name: f.name, text: await f.text() });
    }
    setFiles((prev) => [...prev.filter((p) => !out.some((o) => o.name === p.name)), ...out].slice(0, 5));
  }

  function describeFiles(fs: FileIn[]) {
    return fs.map((f) => {
      const lines = f.text.split(/\r?\n/).filter((l) => l.trim());
      return `[Attached file: ${f.name} — ${Math.max(0, lines.length - 1)} rows. Columns: ${lines[0] ?? ""}. First rows:\n${lines.slice(1, 4).join("\n")}]`;
    }).join("\n");
  }

  function finish(base: Chat, out: Reply) {
    const turn = out.messages.length;
    const steps = [...(out.ran ? [out.ran] : []), ...out.steps];
    upsert({ ...base, messages: out.messages, pending: out.pending, activity: steps.length ? { ...base.activity, [turn]: steps } : base.activity, updated: Date.now() });
  }

  async function send(text: string) {
    const content = text.trim();
    if (!content || busy) return;
    setError(null);
    const note = files.length ? `\n\n${describeFiles(files)}` : "";
    const base: Chat = chat && chat.mine !== false ? chat : { id: crypto.randomUUID(), title: content.slice(0, 60), messages: [], pending: null, activity: {}, updated: Date.now() };
    const draft: Chat = { ...base, pending: null, messages: [...base.messages, { role: "user", content: content + note }], updated: Date.now() };
    upsert(draft);
    setChatId(draft.id);
    setInput("");
    await ask(draft, allFiles(draft));
  }

  async function ask(draft: Chat, sendFiles: FileIn[]) {
    setError(null);
    setRetry(null);
    setBusy("thinking");
    try {
      const out = await api<Reply>("/api/sparky/chat", { method: "POST", body: JSON.stringify({ messages: draft.messages, files: sendFiles }) });
      finish(draft, out);
    } catch (e) {
      setError(e instanceof Error ? e.message : "Sparky couldn't answer. Try again.");
      setRetry(() => () => { void ask(draft, sendFiles); });
    } finally {
      setBusy(false);
    }
  }

  // Files stay with the chat for this visit so an approved import still has them.
  const [chatFiles, setChatFiles] = useState<Record<string, FileIn[]>>({});
  function allFiles(c: Chat) {
    const merged = [...(chatFiles[c.id] ?? []), ...files.filter((f) => !(chatFiles[c.id] ?? []).some((x) => x.name === f.name))];
    if (files.length) { setChatFiles((p) => ({ ...p, [c.id]: merged })); setFiles([]); }
    return merged;
  }

  async function decide(approve: boolean) {
    if (!chat || busy) return;
    const current = chat;
    setError(null);
    setRetry(null);
    setBusy(approve ? "running" : "thinking");
    try {
      const out = await api<Reply>("/api/sparky/decide", { method: "POST", body: JSON.stringify({ messages: current.messages, files: chatFiles[current.id] ?? [], approve }) });
      finish(current, out);
    } catch (e) {
      setError(e instanceof Error ? e.message : "That didn't go through. Try again.");
      // Approving again is safe: an action that already ran isn't run twice.
      setRetry(() => () => { void decide(approve); });
    } finally {
      setBusy(false);
    }
  }

  function startBlock(b: (typeof BLOCKS)[number]) {
    setPanel(false);
    setInput(b.prompt);
    if (b.attach) fileRef.current?.click();
    boxRef.current?.focus();
  }

  function newChat() {
    setChatId(null);
    setInput("");
    setFiles([]);
    setError(null);
    setRetry(null);
    setPanel(false);
  }

  function remove(id: string) {
    setChats((prev) => prev.filter((c) => c.id !== id));
    api(`/api/sparky/chats/${id}`, { method: "DELETE" }).catch(() => {});
    if (id === chatId) newChat();
  }

  const name = cfg?.user;
  const composer = (
    <form
      onSubmit={(e) => { e.preventDefault(); send(input); }}
      className="rounded-[22px] border border-zinc-200 bg-white p-2 shadow-[0_1px_0_rgba(0,0,0,0.02),0_12px_32px_-16px_rgba(33,27,24,0.18)] focus-within:border-brand-300"
    >
      {files.length > 0 && (
        <div className="flex flex-wrap gap-2 px-2 pt-1 pb-2">
          {files.map((f) => (
            <span key={f.name} className="inline-flex items-center gap-1.5 rounded-lg border border-zinc-200 bg-zinc-50 px-2 py-1 text-xs text-zinc-700">
              <FileSpreadsheet className="h-3.5 w-3.5 text-emerald-600" />
              {f.name}
              <button type="button" onClick={() => setFiles((p) => p.filter((x) => x.name !== f.name))} aria-label={`Remove ${f.name}`} className="text-zinc-400 hover:text-zinc-700">
                <X className="h-3 w-3" />
              </button>
            </span>
          ))}
        </div>
      )}
      <textarea
        ref={boxRef}
        value={input}
        onChange={(e) => setInput(e.target.value)}
        onInput={(e) => { const el = e.currentTarget; el.style.height = "auto"; el.style.height = `${Math.min(el.scrollHeight, 192)}px`; }}
        enterKeyHint="send"
        onKeyDown={(e) => { if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing) { e.preventDefault(); send(input); } }}
        rows={chat ? 1 : 2}
        placeholder={chat ? "Reply to Sparky…" : "What should your agents do today?"}
        className="block max-h-48 min-h-[44px] w-full resize-none bg-transparent px-3 py-2 text-[15px] text-zinc-900 placeholder:text-zinc-400 focus:outline-none"
      />
      <div className="flex items-center gap-1.5 px-1">
        <input ref={fileRef} type="file" accept=".csv,.tsv,.txt,.xlsx,.xlsm" multiple hidden onChange={(e) => { pickFiles(e.target.files); e.target.value = ""; }} />
        <button type="button" onClick={() => fileRef.current?.click()} className="inline-flex h-9 items-center gap-1.5 rounded-xl px-2.5 text-sm text-zinc-500 hover:bg-zinc-100 hover:text-zinc-800" aria-label="Attach a spreadsheet">
          <Paperclip className="h-4 w-4" />
          <span className="hidden sm:inline">Spreadsheet</span>
        </button>
        <MicButton className="h-9 w-9" onText={(t) => setInput((v) => appendDictation(v, t))} />
        <span className="inline-flex h-7 items-center gap-1 rounded-full border border-zinc-200 px-2.5 text-xs font-medium text-zinc-600">
          <Zap className="h-3 w-3 fill-brand-500 text-brand-500" /> BlackSync Flash
        </span>
        <button
          type="submit"
          disabled={!input.trim() || !!busy}
          className="ml-auto inline-flex h-9 w-9 items-center justify-center rounded-xl bg-zinc-900 text-white transition hover:bg-brand-600 disabled:bg-zinc-200 disabled:text-zinc-400"
          aria-label="Send"
        >
          <ArrowUp className="h-4 w-4" />
        </button>
      </div>
    </form>
  );

  return (
    <div className="-mx-4 -my-6 flex min-h-[calc(100dvh-1rem)] sm:-mx-8 sm:-my-8">
      {/* Chats: pinned to the screen like a chat app's sidebar */}
      <aside className={cn(
        "fixed inset-y-0 left-0 z-40 flex w-64 flex-col border-r border-zinc-200 bg-[#f4f1ee] transition-transform lg:sticky lg:top-0 lg:z-auto lg:h-screen lg:translate-x-0",
        panel ? "translate-x-0" : "-translate-x-full",
      )}>
        <div className="flex items-center gap-2 px-4 pt-4 pb-3">
          <Pixel art={SPARKY} size={22} />
          <span className="font-display text-[15px] font-semibold text-zinc-900">Sparky</span>
          <button onClick={() => setPanel(false)} className="ml-auto rounded-lg p-1 text-zinc-500 hover:bg-white lg:hidden" aria-label="Close chats"><X className="h-4 w-4" /></button>
        </div>
        <div className="space-y-0.5 px-3">
          <SideItem icon={MessageSquarePlus} label="New chat" onClick={newChat} strong />
          <label className="flex items-center gap-2.5 rounded-lg px-2.5 py-1.5 text-sm text-zinc-600 focus-within:bg-white hover:bg-white/60">
            <Search className="h-4 w-4 shrink-0 text-zinc-500" />
            <input value={query} onChange={(e) => setQuery(e.target.value)} placeholder="Search chats"
              className="min-w-0 flex-1 bg-transparent placeholder:text-zinc-600 focus:outline-none focus:placeholder:text-zinc-400" />
          </label>
        </div>
        <p className="mt-4 px-5 pb-1 text-[11px] font-medium uppercase tracking-wider text-zinc-400">Sparky can do</p>
        <div className="space-y-0.5 px-3">
          {CAN_DO.map((b) => (
            <SideItem key={b.label} icon={b.icon} label={b.label} soon={b.soon}
              onClick={b.prompt ? () => { newChat(); setPanel(false); setInput(b.prompt!); boxRef.current?.focus(); } : undefined} />
          ))}
        </div>
        <p className="mt-4 px-5 pb-1 text-[11px] font-medium uppercase tracking-wider text-zinc-400">Go to</p>
        <div className="space-y-0.5 px-3">
          <SideItem icon={Megaphone} label="Campaigns" href="/campaigns" />
          <SideItem icon={Hash} label="Phone numbers" href="/phone-numbers" />
        </div>
        <div className="mt-4 min-h-0 flex-1 overflow-y-auto px-3 pb-3">
          {chats.length === 0 && <p className="px-2.5 py-1 text-sm text-zinc-400">Your chats show up here.</p>}
          {groupChats(chats.filter((c) => !query.trim() || c.title.toLowerCase().includes(query.trim().toLowerCase()))).map(([label, list]) => (
            <div key={label} className="mb-3">
              <p className="px-2 pb-1 text-[11px] font-medium uppercase tracking-wider text-zinc-400">{label}</p>
              {list.map((c) => (
                <div key={c.id} className={cn("group flex items-center rounded-lg", c.id === chatId ? "bg-white shadow-sm" : "hover:bg-white/60")}>
                  <button onClick={() => { setChatId(c.id); setPanel(false); }} className="min-w-0 flex-1 truncate px-2.5 py-1.5 text-left text-sm text-zinc-700">
                    {c.title}
                    {c.mine === false && c.author && <span className="block truncate text-[11px] text-zinc-400">{c.author}</span>}
                  </button>
                  {c.mine !== false && <button onClick={() => remove(c.id)} className="mr-1 rounded p-1 text-zinc-400 hover:text-red-600 lg:hidden lg:group-hover:block lg:group-focus-within:block" aria-label="Delete chat">
                    <Trash2 className="h-3.5 w-3.5" />
                  </button>}
                </div>
              ))}
            </div>
          ))}
        </div>
        <div className="border-t border-zinc-200 p-3">
          <div className="flex items-start gap-2 rounded-xl bg-white/70 px-3 py-2.5 text-xs text-zinc-500">
            <ShieldCheck className="mt-0.5 h-4 w-4 shrink-0 text-brand-600" />
            <span>Sparky asks before it dials, spends or changes anything. Runs on <span className="font-medium text-zinc-700">BlackSync Flash</span>.</span>
          </div>
        </div>
      </aside>
      {panel && <button className="fixed inset-0 z-30 bg-black/20 lg:hidden" onClick={() => setPanel(false)} aria-label="Close chats" />}

      {/* Conversation */}
      <section className="relative flex min-w-0 flex-1 flex-col overflow-x-hidden">
        <div className="sticky top-0 z-20 border-b border-amber-200 bg-amber-50/95 px-4 py-3 backdrop-blur sm:px-8">
          <div className="mx-auto flex max-w-3xl items-start gap-3">
            <span className="mt-0.5 flex h-7 w-7 shrink-0 items-center justify-center rounded-full bg-amber-100 text-amber-700 ring-1 ring-amber-200">
              <Wrench className="h-3.5 w-3.5" />
            </span>
            <div className="min-w-0 text-sm">
              <p className="font-semibold text-amber-900">Sparky is in early access</p>
              <p className="mt-0.5 text-amber-800">
                It can get things wrong. Check anything important before you rely on it.
              </p>
            </div>
          </div>
        </div>
        <div className="flex items-center gap-2 px-4 pt-4 sm:px-8 lg:hidden">
          <button onClick={() => setPanel(true)} className="rounded-lg p-1.5 text-zinc-600 hover:bg-white" aria-label="Show chats"><PanelLeft className="h-5 w-5" /></button>
        </div>

        {!chat ? (
          <div className="mx-auto flex w-full max-w-3xl flex-1 flex-col justify-center px-4 py-10 sm:px-8">
            <motion.div initial={{ opacity: 0, y: 8 }} animate={{ opacity: 1, y: 0 }} className="mb-7 flex flex-col items-center text-center">
              <motion.div animate={{ y: [0, -4, 0] }} transition={{ duration: 2.4, repeat: Infinity, ease: "easeInOut" }}>
                <Pixel art={SPARKY} size={64} title="Sparky" />
              </motion.div>
              {cfg?.org && (
                <span className={cn("mt-4 inline-flex items-center gap-1.5 rounded-full px-3 py-1 text-xs font-medium",
                  cfg.viewing_as_admin ? "bg-amber-100 text-amber-800" : "bg-white/80 text-zinc-600 ring-1 ring-zinc-200")}>
                  {cfg.viewing_as_admin ? `Viewing ${cfg.org} as admin` : `Working in ${cfg.org}`}
                </span>
              )}
              <h1 className="mt-4 font-display text-3xl font-semibold tracking-tight text-zinc-900 sm:text-4xl">
                {greeting()}{name ? `, ${name}` : ""}. <span className="text-brand-600">Let&apos;s fill your calendar.</span>
              </h1>
              <p className="mt-2 max-w-lg text-[15px] text-zinc-500">
                Tell Sparky what you want in plain words. It sets up campaigns, loads your lists and reviews your calls,
                and asks before anything dials or costs money.
              </p>
            </motion.div>
            {composer}
            <div className="mt-3 flex flex-wrap justify-center gap-2">
              {QUICK.map((q) => (
                <button key={q} onClick={() => send(q)} className="rounded-full border border-zinc-200 bg-white/70 px-3 py-1.5 text-xs text-zinc-600 hover:border-brand-300 hover:text-zinc-900">
                  {q}
                </button>
              ))}
            </div>
            <div className="mt-10">
              <p className="mb-3 text-sm font-medium text-zinc-900">Get started <span className="font-normal text-zinc-400">— choose a building block</span></p>
              <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                {BLOCKS.map((b, i) => (
                  <motion.button
                    key={b.title}
                    initial={{ opacity: 0, y: 10 }}
                    animate={{ opacity: 1, y: 0 }}
                    transition={{ delay: 0.05 * i }}
                    onClick={() => startBlock(b)}
                    className="group flex items-center gap-4 rounded-2xl border border-zinc-200 bg-white p-4 text-left transition hover:-translate-y-0.5 hover:border-brand-300 hover:shadow-[0_12px_28px_-18px_rgba(236,101,60,0.6)]"
                  >
                    <span className="flex h-14 w-14 shrink-0 items-center justify-center rounded-xl bg-brand-50 transition group-hover:bg-brand-100">
                      <Pixel art={b.art} size={34} />
                    </span>
                    <span>
                      <span className="block font-medium text-zinc-900">{b.title}</span>
                      <span className="block text-sm text-zinc-500">{b.text}</span>
                    </span>
                  </motion.button>
                ))}
              </div>
            </div>
          </div>
        ) : (
          <>
            <div className="mx-auto w-full max-w-3xl flex-1 px-4 pt-6 pb-40 sm:px-8">
              {visible.map((m, i) => {
                const index = chat.messages.indexOf(m);
                const steps = chat.activity[index + 1] ?? [];
                return (
                  <div key={i} className="mb-5">
                    {m.role === "user" ? (
                      <div className="flex justify-end">
                        <div className="max-w-[85%] whitespace-pre-wrap rounded-2xl [overflow-wrap:anywhere] rounded-br-md bg-zinc-900 px-4 py-2.5 text-[15px] text-white">
                          {m.content.split("\n\n[Attached file:")[0]}
                          {m.content.includes("[Attached file:") && (
                            <span className="mt-1.5 flex items-center gap-1 text-xs text-zinc-300"><FileSpreadsheet className="h-3.5 w-3.5" /> spreadsheet attached</span>
                          )}
                        </div>
                      </div>
                    ) : (
                      <div className="flex gap-3">
                        <Pixel art={SPARKY} size={22} className="mt-1 shrink-0" />
                        <div className="min-w-0 flex-1">
                          {m.content.trim() && <Rich text={m.content} />}
                          <ToolResults results={toolResultsBefore(chat.messages, index)} />
                          {steps.length > 0 && <StepChips steps={steps} />}
                        </div>
                      </div>
                    )}
                  </div>
                );
              })}

              <AnimatePresence>
                {chat.pending && !busy && chat.mine !== false && (
                  <motion.div initial={{ opacity: 0, y: 8 }} animate={{ opacity: 1, y: 0 }} exit={{ opacity: 0 }} className="mb-5 ml-8 rounded-2xl border border-brand-200 bg-brand-50/60 p-4">
                    <div className="flex items-start gap-3">
                      <ShieldCheck className="mt-0.5 h-5 w-5 shrink-0 text-brand-600" />
                      <div className="min-w-0 flex-1">
                        <p className="text-sm font-semibold text-zinc-900">Approve: {chat.pending.title}</p>
                        <p className="mt-0.5 max-h-80 overflow-y-auto whitespace-pre-line text-sm text-zinc-600 [overflow-wrap:anywhere]">{chat.pending.summary}</p>
                        {chat.pending.spends && <p className="mt-1 text-xs text-brand-700">This dials real people or costs money.</p>}
                        <div className="mt-3 flex gap-2">
                          <button onClick={() => decide(true)} className="inline-flex items-center gap-1.5 rounded-lg bg-zinc-900 px-3.5 py-1.5 text-sm font-medium text-white hover:bg-brand-600">
                            <Check className="h-4 w-4" /> Approve
                          </button>
                          <button onClick={() => decide(false)} className="rounded-lg border border-zinc-300 bg-white px-3.5 py-1.5 text-sm text-zinc-700 hover:bg-zinc-50">
                            Not now
                          </button>
                        </div>
                      </div>
                    </div>
                  </motion.div>
                )}
              </AnimatePresence>

              {busy && (
                <div className="mb-5 flex items-center gap-3 text-sm text-zinc-500">
                  <AiOrb state={busy === "running" ? "tool-call" : "thinking"} size="md" />
                  {busy === "running" ? "Working on it…" : "Sparky is thinking…"}
                </div>
              )}
              {error && (
                <div className="mb-5 flex flex-wrap items-center gap-3 rounded-xl bg-red-50 px-4 py-2.5 text-sm text-red-700">
                  <span className="min-w-0 flex-1">{error}</span>
                  {retry && !busy && (
                    <button onClick={() => retry()} className="rounded-lg border border-red-200 bg-white px-3 py-1 text-xs font-medium text-red-700 hover:bg-red-100">
                      Try again
                    </button>
                  )}
                </div>
              )}
              <div ref={endRef} />
            </div>
            <div className="sticky bottom-0 bg-gradient-to-t from-[#f8f6f3] via-[#f8f6f3] to-transparent px-4 pt-6 pb-5 sm:px-8">
              <div className="mx-auto max-w-3xl">
                {chat.mine === false ? (
                  <p className="rounded-2xl border border-amber-200 bg-amber-50 px-4 py-3 text-center text-sm text-amber-800">
                    Read-only: this is {chat.author ?? "a team member"}&apos;s Sparky chat. Start a new chat to talk to Sparky yourself.
                  </p>
                ) : composer}
                <p className="mt-2 text-center text-[11px] text-zinc-400">Sparky asks before it dials, spends or changes anything.</p>
              </div>
            </div>
          </>
        )}
        {!chat && error && <p className="mx-auto mb-6 max-w-3xl rounded-xl bg-red-50 px-4 py-2.5 text-sm text-red-700">{error}</p>}
      </section>
    </div>
  );
}

function StepChips({ steps }: { steps: (Step & { approved?: boolean })[] }) {
  return (
    <div className="mt-2 flex flex-wrap gap-1.5">
      {steps.map((s, i) => (
        <span key={i} className={cn(
          "inline-flex items-center gap-1 rounded-full border px-2 py-0.5 text-[11px]",
          s.approved === false ? "border-zinc-200 text-zinc-400 line-through" : s.ok ? "border-zinc-200 bg-white text-zinc-500" : "border-red-200 bg-red-50 text-red-600",
        )}>
          {s.approved ? <Check className="h-3 w-3 text-emerald-600" /> : <Wrench className="h-3 w-3" />}
          {s.title}
        </span>
      ))}
    </div>
  );
}

function SideItem({ icon: Icon, label, onClick, href, strong, soon }: { icon: ComponentType<{ className?: string }>; label: string; onClick?: () => void; href?: string; strong?: boolean; soon?: boolean }) {
  if (soon) {
    return (
      <div className="flex w-full cursor-default items-center gap-2.5 rounded-lg px-2.5 py-1.5 text-sm text-zinc-400" title="Coming soon">
        <Icon className="h-4 w-4 shrink-0 text-zinc-300" />{label}
        <span className="ml-auto rounded-full bg-zinc-200/70 px-1.5 py-px text-[10px] font-medium text-zinc-500">Soon</span>
      </div>
    );
  }
  const cls = cn("flex w-full items-center gap-2.5 rounded-lg px-2.5 py-1.5 text-left text-sm hover:bg-white/60",
    strong ? "font-medium text-zinc-900" : "text-zinc-600 hover:text-zinc-900");
  const inner = <><Icon className={cn("h-4 w-4 shrink-0", strong ? "text-brand-600" : "text-zinc-500")} />{label}</>;
  return href ? <Link href={href} className={cls}>{inner}</Link> : <button onClick={onClick} className={cls}>{inner}</button>;
}

/** Saved chats come back from the server; never let one odd row take the page down. */
function tidyChat(c: Chat): Chat {
  const messages = (Array.isArray(c.messages) ? c.messages : [])
    .filter((m) => m && typeof m === "object")
    .map((m) => ({ ...m, content: typeof m.content === "string" ? m.content : "" }));
  const activity: Record<number, Step[]> = {};
  for (const [k, v] of Object.entries(c.activity && typeof c.activity === "object" ? c.activity : {})) if (Array.isArray(v)) activity[Number(k)] = v;
  return { ...c, title: typeof c.title === "string" && c.title ? c.title : "Untitled chat", messages, activity, updated: Number(c.updated) || 0 };
}

function groupChats(chats: Chat[]): [string, Chat[]][] {
  const day = 86_400_000;
  const start = new Date(); start.setHours(0, 0, 0, 0);
  const t = start.getTime();
  const groups: [string, Chat[]][] = [["Today", []], ["Yesterday", []], ["Previous 7 days", []], ["Older", []]];
  for (const c of [...chats].sort((a, b) => b.updated - a.updated)) {
    const i = c.updated >= t ? 0 : c.updated >= t - day ? 1 : c.updated >= t - 7 * day ? 2 : 3;
    groups[i][1].push(c);
  }
  return groups.filter(([, list]) => list.length);
}


// ── Results Sparky's tools returned, shown as the app's own components ──────

const PEOPLE_TOOLS = new Set(["create_lead_agent", "run_lead_agent", "deep_search_prospects", "list_prospects", "save_lookup_to_contacts"]);
const CONTACT_ID = /"contact_id":\s*"([0-9a-f-]{36})"/g;

/** Tool results between this reply and the user's message before it. */
function toolResultsBefore(messages: Msg[], index: number): Msg[] {
  const out: Msg[] = [];
  for (let i = index - 1; i >= 0 && messages[i].role !== "user"; i--) if (messages[i].role === "tool") out.unshift(messages[i]);
  return out;
}

function numberAfter(text: string, key: string): number | undefined {
  const m = text.match(new RegExp(`"${key}":\\s*(\\d+)`));
  return m ? Number(m[1]) : undefined;
}

function ToolResults({ results }: { results: Msg[] }) {
  const ids: string[] = [];
  let low: { balance?: number; needed?: number } | null = null;
  for (const r of results) {
    const text = r.content || "";
    if (r.name ? !PEOPLE_TOOLS.has(r.name) : !text.includes('"people"')) continue;
    for (const m of text.matchAll(CONTACT_ID)) if (!ids.includes(m[1])) ids.push(m[1]);
    if (text.includes('"insufficient_balance"')) low = { balance: numberAfter(text, "balance_cents"), needed: numberAfter(text, "needed_cents") };
  }
  if (!ids.length && !low) return null;
  return (
    <div className="mt-3 space-y-3">
      {ids.length > 0 && <FoundContacts ids={ids.slice(0, 50)} total={ids.length} />}
      {low && <TopUpCard balanceCents={low.balance} neededCents={low.needed} />}
    </div>
  );
}

/** Contacts Sparky found, loaded from Contacts and shown with the same row as the Contacts list. */
function FoundContacts({ ids, total }: { ids: string[]; total: number }) {
  const router = useRouter();
  const { data } = useSWR<{ items?: Contact[] }>(`/api/contacts/?page_size=50&ids=${ids.join(",")}`, fetcher);
  const items = data?.items ?? [];
  if (data && !items.length) return null;
  return (
    <div className="overflow-hidden rounded-2xl border border-zinc-200 bg-white">
      <div className="flex items-center justify-between border-b border-zinc-100 px-4 py-2 text-xs font-medium text-zinc-500">
        <span>{total} {total === 1 ? "contact" : "contacts"} added</span>
        <Link href="/contacts" className="text-brand-700 hover:text-brand-800">Open Contacts</Link>
      </div>
      {!data ? (
        <div className="px-4 py-3 text-sm text-zinc-400">Loading…</div>
      ) : (
        <ul className="divide-y divide-zinc-100">
          {items.map((c) => (
            <li key={c.id}><ContactListItem c={c} detail="full" onOpen={() => router.push(`/contacts/${c.id}`)} /></li>
          ))}
        </ul>
      )}
    </div>
  );
}

const dollars = (c?: number) => (c == null || Number.isNaN(c) ? "" : `$${(c / 100).toFixed(2)}`);

/** The wallet can't cover the next found contact: top up from here. */
function TopUpCard({ balanceCents, neededCents }: { balanceCents?: number; neededCents?: number }) {
  return (
    <div className="rounded-2xl border border-amber-200 bg-amber-50/60 p-4">
      <div className="text-sm font-semibold text-zinc-900">Wallet: {dollars(balanceCents) || "too low"}</div>
      <p className="mt-0.5 text-sm text-zinc-600">
        Found contacts cost from {dollars(neededCents) || "$0.17"}. Charged only when a verified email or phone comes back.
      </p>
      <div className="mt-3 flex flex-wrap gap-2">
        {[1000, 2000, 5000].map((c) => (
          <Link key={c} href={`/billing?tab=lookups&topup=${c}`} className="rounded-lg bg-zinc-900 px-3 py-1.5 text-sm font-medium text-white hover:bg-zinc-800">
            Add ${c / 100}
          </Link>
        ))}
        <Link href="/billing?tab=lookups&topup=custom" className="rounded-lg border border-zinc-300 bg-white px-3 py-1.5 text-sm font-medium text-zinc-800 hover:bg-zinc-50">
          Other amount
        </Link>
      </div>
    </div>
  );
}

// SurAgil.pm en Netlify: la misma API REST que app/server.py, como una función de Netlify
// con la base de datos Postgres de Netlify. La interfaz (app/static/index.html) no cambia.
import type { Config, Context } from "@netlify/functions";
import { getDatabase } from "@netlify/database";
import crypto from "node:crypto";
import dns from "node:dns";
import net from "node:net";
import tls from "node:tls";

export const VERSION = "1.9.0";

// ---------- configuración (variables de entorno de Netlify) ----------
const env = (k: string) => (process.env[k] || "").trim();
const truthy = (v: string) => ["1", "true", "si", "sí", "yes", "on"].includes(v.toLowerCase());
const list = (v: string) => v.split(",").map((x) => x.trim().toLowerCase().replace(/^@/, "")).filter(Boolean);
const CFG = {
  base_url: env("BASE_URL"),
  open_registration: truthy(env("OPEN_REGISTRATION")),
  registration_domains: list(env("REGISTRATION_DOMAINS")),
  admin_emails: list(env("ADMIN_EMAILS")),
  smtp: {
    enabled: !!env("SMTP_HOST"), host: env("SMTP_HOST"), port: Number(env("SMTP_PORT") || 587),
    user: env("SMTP_USER"), password: env("SMTP_PASSWORD"), from: env("SMTP_FROM"),
    security: env("SMTP_SECURITY") || "starttls",
  } as Smtp,
};

const STATUSES = ["todo", "doing", "review", "done"];
const PRIOS = ["alta", "media", "baja"];
const PROJECT_ROLES = ["gestor", "colaborador", "lector"];
const TASK_ROLES = ["colaborador", "lector"];
const RANK: Record<string, number> = { lector: 1, colaborador: 2, gestor: 3 };
const EMAIL_RE = /^[^@\s]+@[^@\s]+\.[^@\s]+$/;
const DATE_RE = /^\d{4}-\d{2}-\d{2}$/;
const USER_RE = /^[A-Za-z0-9_.-]{3,30}$/;
const AVATAR_RE = /^data:image\/(jpeg|png|webp);base64,[A-Za-z0-9+/=]+$/;
const PREF_DEFAULTS: Record<string, any> = {
  time12: false, week_start: 1, name_display: "full", dark: false, n_assign: true, n_comment: true, n_mention: true,
};
const LIMITS: Record<string, [number, number]> = {
  login: [10, 300], register: [5, 3600], forgot: [5, 3600], reset: [10, 900], join: [20, 3600],
};

type Row = Record<string, any>;
type Smtp = { enabled: boolean; host: string; port: number; user: string; password: string; from: string; security: string; provider?: string };

class ApiError extends Error {
  // keep=true: se guarda lo hecho en la petición aunque responda con error (intentos fallidos)
  constructor(public code: number, msg: string, public keep = false) { super(msg); }
}

const now = () => Date.now() / 1000;
const sleep = (ms: number) => new Promise((r) => setTimeout(r, ms));
const token = (n: number) => crypto.randomBytes(n).toString("base64url");
const hex = (n: number) => crypto.randomBytes(n).toString("hex");
const hashPw = (pw: string, salt: string) =>
  crypto.pbkdf2Sync(pw, Buffer.from(salt, "hex"), 200_000, 32, "sha256").toString("hex");
const same = (a: string, b: string) => {
  const x = Buffer.from(a), y = Buffer.from(b);
  return x.length === y.length && crypto.timingSafeEqual(x, y);
};
const jl = (s: string) => { try { const v = JSON.parse(s || "[]"); return Array.isArray(v) ? v : []; } catch { return []; } };

// ---------- base de datos ----------
const conv = (sql: string) => { let i = 0; return sql.replace(/\?/g, () => "$" + ++i); };
let _db: ReturnType<typeof getDatabase> | null = null;
const database = () => (_db ??= getDatabase());

class Tx {
  constructor(public c: any) {}
  async all(sql: string, ...p: any[]): Promise<Row[]> { return (await this.c.query(conv(sql), p)).rows; }
  async one(sql: string, ...p: any[]): Promise<Row | undefined> { return (await this.all(sql, ...p))[0]; }
  async run(sql: string, ...p: any[]) { await this.c.query(conv(sql), p); }
}
// fuera de la transacción (queda guardado aunque la petición falle): límites de intentos
const pool = (): any => database().pool;
const direct = async (sql: string, ...p: any[]) => (await pool().query(conv(sql), p)).rows as Row[];

type R = { req: Request; ctx: Context; tx: Tx; user: Row | null; body: Row; m: RegExpMatchArray; cookie: string };

// ---------- utilidades ----------
function publicBase(r: R) {
  if (CFG.base_url) return CFG.base_url.replace(/\/$/, "");
  return new URL(r.req.url).origin;
}
const inviteLink = (r: R, tok: string) => `${publicBase(r)}/?invite=${tok}`;

function getPrefs(u: Row) {
  let d: Row = {};
  try { d = JSON.parse(u.prefs || "{}"); } catch {}
  const out = { ...PREF_DEFAULTS };
  for (const k of Object.keys(d)) if (k in PREF_DEFAULTS) out[k] = d[k];
  return out;
}

async function rateLimit(r: R, action: string) {
  const [mx, win] = LIMITS[action];
  const key = action + "|" + (r.ctx.ip || "?");
  const t = now();
  const { n } = (await r.tx.one("SELECT COUNT(*)::int AS n FROM rate_hits WHERE key=? AND at>?", key, t - win))!;
  if (n >= mx) throw new ApiError(429, "Demasiados intentos desde esta conexión. Espera unos minutos y vuelve a intentar.", true);
  await r.tx.run("INSERT INTO rate_hits(key,at) VALUES(?,?)", key, t);
  if (Math.random() < 0.03) await r.tx.run("DELETE FROM rate_hits WHERE at<?", t - 3600);
}

async function newSession(tx: Tx, uid: number) {
  const tok = token(32);
  await tx.run("INSERT INTO sessions(token,user_id,created) VALUES(?,?,?)", tok, uid, now());
  return tok;
}
async function makeUser(tx: Tx, email: string, name: string, pw: string, admin: boolean) {
  const salt = hex(16);
  const row = await tx.one(
    "INSERT INTO users(email,name,salt,pass_hash,is_admin,created) VALUES(?,?,?,?,?,?) RETURNING id",
    email, name, salt, hashPw(pw, salt), admin ? 1 : 0, now());
  return row!.id as number;
}

// ---------- permisos ----------
async function projectRole(tx: Tx, u: Row, pid: number): Promise<string | null> {
  if (u.is_admin) return "gestor";
  const p = await tx.one("SELECT owner_id FROM projects WHERE id=?", pid);
  if (!p) return null;
  if (p.owner_id === u.id) return "gestor";
  const m = await tx.one("SELECT role FROM members WHERE scope='project' AND scope_id=? AND status='activo' AND email=?", pid, u.email);
  return m ? m.role : null;
}
async function taskRole(tx: Tx, u: Row, t: Row): Promise<string | null> {
  const r = await projectRole(tx, u, t.project_id);
  if (r) return r;
  const m = await tx.one("SELECT role FROM members WHERE scope='task' AND scope_id=? AND status='activo' AND email=?", t.id, u.email);
  return m ? m.role : null;
}
function need(role: string | null, minimum: string) {
  if (!role || RANK[role] < RANK[minimum]) throw new ApiError(403, "No tienes permiso para esta acción.");
}
async function getTask(tx: Tx, tid: number) {
  const t = await tx.one("SELECT * FROM tasks WHERE id=?", tid);
  if (!t) throw new ApiError(404, "La tarjeta no existe.");
  return t;
}

// ---------- serialización ----------
function taskDict(t: Row, role: string | null, comments: Row[]) {
  return {
    id: t.id, project_id: t.project_id, title: t.title, desc: t.descr, status: t.status, prio: t.prio,
    start: t.start, due: t.due, labels: jl(t.labels), check: jl(t.checklist), time: t.time || 0,
    assignee: t.assignee, created: t.created, role, comments, est: t.est || 0, milestone: t.milestone || "", num: 0,
    imp: t.imp || 0, urg: t.urg || 0,
  };
}
const METHODS = ["kanban", "scrum", "gtd", "eisenhower", "design", "lean"];
const DEF_STAGES = ["Por hacer", "En curso", "En revisión", "Hecho"];
const projExtra = (p: Row) => ({ method: p.method || "kanban", stages: p.stages ? jl(p.stages) : [], wip: p.wip || 0 });
function cleanProjectFields(b: Row) {
  const f: Row = {};
  if ("name" in b) { const n = String(b.name || "").trim(); if (!n) throw new ApiError(400, "Escribe un nombre para el proyecto."); f.name = n.slice(0, 120); }
  if ("color" in b) f.color = String(b.color || "#0357DD").slice(0, 20);
  if ("description" in b) f.description = String(b.description || "").slice(0, 2000);
  if ("method" in b) { if (!METHODS.includes(b.method)) throw new ApiError(400, "Forma de gestión no válida."); f.method = b.method; }
  if ("stages" in b) {
    const st = b.stages || [];
    if (st.length && (!Array.isArray(st) || st.length !== 4)) throw new ApiError(400, "Las etapas deben ser cuatro.");
    f.stages = st.length ? JSON.stringify(st.map((x: any, i: number) => String(x).trim().slice(0, 30) || DEF_STAGES[i])) : "";
  }
  if ("wip" in b) { const w = Number(b.wip || 0); if (!Number.isFinite(w)) throw new ApiError(400, "El límite debe ser un número."); f.wip = Math.max(0, Math.min(Math.trunc(w), 50)); }
  return f;
}

async function bootstrap(r: R, u: Row) {
  const tx = r.tx;
  const projects: Row[] = [], pids = new Set<number>(), proles: Record<number, string> = {};
  // solo los proyectos de esta persona, con su rol, en una consulta (no recorre toda la base)
  const mine = u.is_admin
    ? await tx.all("SELECT p.*, 'gestor' AS r FROM projects p ORDER BY p.created")
    : await tx.all(`SELECT p.*, CASE WHEN p.owner_id=? THEN 'gestor' ELSE m.role END AS r FROM projects p
        LEFT JOIN members m ON m.scope='project' AND m.scope_id=p.id AND m.status='activo' AND m.email=?
        WHERE p.owner_id=? OR m.id IS NOT NULL ORDER BY p.created`, u.id, u.email, u.id);
  for (const p of mine) {
    const role = p.r as string;
    if (role) {
      pids.add(p.id); proles[p.id] = role;
      projects.push({ id: p.id, name: p.name, color: p.color, description: p.description, owner_id: p.owner_id, role, ...projExtra(p) });
    }
  }
  const rows = new Map<number, [Row, string | null]>();
  if (pids.size) for (const t of await tx.all("SELECT * FROM tasks WHERE project_id = ANY(?)", [...pids])) rows.set(t.id, [t, proles[t.project_id]]);
  for (const t of await tx.all(
    "SELECT t.*, m.role AS mrole FROM tasks t JOIN members m ON m.scope='task' AND m.scope_id=t.id AND m.status='activo' AND m.email=?", u.email)) {
    if (rows.has(t.id)) continue;
    rows.set(t.id, [t, t.mrole]);
    if (!pids.has(t.project_id) && !projects.some((p) => p.id === t.project_id)) {
      const p = await tx.one("SELECT * FROM projects WHERE id=?", t.project_id);
      if (p) projects.push({ id: p.id, name: p.name, color: p.color, description: "", owner_id: p.owner_id, role: "tarjeta", ...projExtra(p) });
    }
  }
  const tids = [...rows.keys()];
  const comments: Record<number, Row[]> = {};
  if (tids.length) {
    for (const cm of await tx.all(
      "SELECT c.*, u.name FROM comments c JOIN users u ON u.id=c.user_id WHERE task_id = ANY(?) ORDER BY c.created", tids))
      (comments[cm.task_id] ||= []).push({ id: cm.id, name: cm.name, text: cm.text, at: cm.created });
  }
  const tasks = [...rows.values()].map(([t, role]) => taskDict(t, role, comments[t.id] || []));
  if (tasks.length) {
    const nums: Record<number, number> = {};
    for (const x of await tx.all(
      "SELECT id, ROW_NUMBER() OVER (PARTITION BY project_id ORDER BY id)::int AS n FROM tasks WHERE project_id = ANY(?)",
      [...new Set(tasks.map((t) => t.project_id))])) nums[x.id] = x.n;
    for (const t of tasks) t.num = nums[t.id] || 0;
  }
  const activity: Row[] = [];
  if (tasks.length) {
    for (const a of await tx.all(
      "SELECT a.*, u.name FROM activity a LEFT JOIN users u ON u.id=a.user_id WHERE a.task_id = ANY(?) ORDER BY a.created DESC LIMIT 80",
      tasks.map((t) => t.id)))
      activity.push({ task_id: a.task_id, name: a.name || "", text: a.text, at: a.created });
  }
  const members: Row[] = [];
  if (pids.size || tids.length) {
    for (const m of await tx.all(
      "SELECT * FROM members WHERE (scope='project' AND scope_id = ANY(?)) OR (scope='task' AND scope_id = ANY(?))", [...pids], tids)) {
      let pid: number;
      if (m.scope === "project" && pids.has(m.scope_id)) pid = m.scope_id;
      else if (m.scope === "task" && rows.has(m.scope_id)) pid = rows.get(m.scope_id)![0].project_id;
      else continue;
      const mine = proles[pid];
      if (mine !== "gestor" && m.status !== "activo") continue;
      const d: Row = { id: m.id, scope: m.scope, scope_id: m.scope_id, email: m.email, role: m.role, status: m.status, project_id: pid };
      if (mine === "gestor") d.token = m.token;
      members.push(d);
    }
  }
  const emails = [...new Set([...members.map((m) => m.email), ...tasks.map((t) => t.assignee).filter(Boolean), u.email])];
  const names: Record<string, string> = {}, avatars: Record<string, string> = {};
  for (const x of await tx.all("SELECT email,name,avatar FROM users WHERE email = ANY(?)", emails)) {
    names[x.email] = x.name;
    if (x.avatar) avatars[x.email] = x.avatar;
  }
  const invites: Row[] = [];
  for (const m of await tx.all("SELECT * FROM members WHERE email=? AND status='pendiente'", u.email)) {
    let label: string | null = null;
    if (m.scope === "project") {
      const tg = await tx.one("SELECT name FROM projects WHERE id=?", m.scope_id); label = tg ? "Proyecto: " + tg.name : null;
    } else {
      const tg = await tx.one("SELECT title FROM tasks WHERE id=?", m.scope_id); label = tg ? "Tarjeta: " + tg.title : null;
    }
    if (label) {
      const inv = await tx.one("SELECT name FROM users WHERE id=?", m.invited_by);
      invites.push({ id: m.id, label, role: m.role, by: inv ? inv.name : "" });
    }
  }
  const gp = projects.filter((p) => p.role === "gestor").map((p) => p.id);
  const links = gp.length
    ? (await tx.all("SELECT * FROM invite_links WHERE project_id = ANY(?) ORDER BY created DESC", gp)).map((l) => ({
        id: l.id, project_id: l.project_id, role: l.role, token: l.token, expires: l.expires, uses: l.uses, max_uses: l.max_uses }))
    : [];
  const me = {
    id: u.id, email: u.email, name: u.name, is_admin: !!u.is_admin, username: u.username || "", job: u.job || "",
    company: u.company || "", bio: u.bio || "", avatar: u.avatar || "", prefs: getPrefs(u),
  };
  return {
    me, avatars, links, projects, tasks, members, names, invites,
    smtp: !!(await smtpCfg(tx)).enabled, base: publicBase(r), activity,
  };
}

// ---------- correo (cliente SMTP propio, sin dependencias) ----------
async function smtpCfg(tx?: Tx): Promise<Smtp> {
  const rows = tx ? await tx.all("SELECT value FROM settings WHERE key='smtp'") : await direct("SELECT value FROM settings WHERE key='smtp'");
  if (rows[0]) { try { return { ...CFG.smtp, ...JSON.parse(rows[0].value) }; } catch {} }
  return CFG.smtp;
}
const mailReady = (s: Smtp) => !!(s.enabled && s.host);
async function saveSmtp(tx: Tx, d: Row) {
  await tx.run("INSERT INTO settings(key,value) VALUES('smtp',?) ON CONFLICT (key) DO UPDATE SET value=EXCLUDED.value", JSON.stringify(d));
}
async function saveStatus(st: Row, tx?: Tx) {
  const sql = "INSERT INTO settings(key,value) VALUES('smtp_status',?) ON CONFLICT (key) DO UPDATE SET value=EXCLUDED.value";
  if (tx) await tx.run(sql, JSON.stringify(st)); else await direct(sql, JSON.stringify(st));
}
function cleanPw(host: string, pw: string) {
  pw = pw || "";
  if (/^\s*([A-Za-z]{4}\s+){3}[A-Za-z]{4}\s*$/.test(pw)) return pw.replace(/\s+/g, "");
  return /(gmail\.com|office365\.com)$/.test(host || "") ? pw.trim() : pw;
}
function smtpErr(name: string, msg: string, code = 0) { const e: any = new Error(msg); e.name = name; e.code = code; return e; }

class SmtpConn {
  sock!: net.Socket | tls.TLSSocket; buf = ""; feats: string[] = []; private waiting: ((l: string | null) => void) | null = null; lines: string[] = []; closed = false; err: any = null;
  attach(s: net.Socket | tls.TLSSocket) {
    this.sock = s; this.buf = ""; this.lines = []; this.closed = false; this.err = null;
    s.setEncoding("utf8"); s.setTimeout(9000);
    s.on("data", (d: string) => { this.buf += d; let i; while ((i = this.buf.indexOf("\n")) >= 0) { this.lines.push(this.buf.slice(0, i).replace(/\r$/, "")); this.buf = this.buf.slice(i + 1); } this.wake(); });
    s.on("timeout", () => { this.err = smtpErr("TimeoutError", "el servidor no respondió a tiempo"); s.destroy(); this.wake(); });
    s.on("error", (e) => { this.err = e; this.wake(); });
    s.on("close", () => { this.closed = true; this.wake(); });
  }
  private wake() { const w = this.waiting; this.waiting = null; w?.(null); }
  private async line(): Promise<string> {
    while (!this.lines.length) {
      if (this.err) throw this.err;
      if (this.closed) throw smtpErr("SMTPServerDisconnected", "Connection unexpectedly closed");
      await new Promise<string | null>((res) => (this.waiting = res));
    }
    return this.lines.shift()!;
  }
  async reply(): Promise<{ code: number; text: string; lines: string[] }> {
    const ls: string[] = [];
    for (;;) { const l = await this.line(); ls.push(l); if (/^\d{3}(?: |$)/.test(l)) break; }
    return { code: Number(ls[ls.length - 1].slice(0, 3)), text: ls.map((l) => l.slice(4)).join(" "), lines: ls };
  }
  send(l: string) { this.sock.write(l + "\r\n"); }
  async cmd(l: string, ok: number[]) { this.send(l); const r = await this.reply(); if (!ok.includes(r.code)) throw smtpErr("SMTPResponseError", `${r.code} ${r.text}`, r.code); return r; }
  async ehlo() {
    const r = await this.cmd("EHLO suragil.pm", [250]);
    this.feats = r.lines.map((l) => l.slice(4).toUpperCase());
    return r;
  }
  close() { try { this.send("QUIT"); } catch {} setTimeout(() => this.sock?.destroy(), 200); }
}

const TLS_CHECK = process.env.SMTP_TLS_INSECURE !== "1"; // solo para pruebas locales con certificados propios
function connectTcp(host: string, port: number, secure: boolean): Promise<net.Socket | tls.TLSSocket> {
  return new Promise((res, rej) => {
    const s = secure ? tls.connect({ host, port, servername: host, timeout: 9000, rejectUnauthorized: TLS_CHECK }) : net.connect({ host, port, timeout: 9000 });
    const done = (e?: any) => { s.removeAllListeners("timeout"); e ? (s.destroy(), rej(e)) : res(s); };
    s.once(secure ? "secureConnect" : "connect", () => done());
    s.once("error", (e) => done(e));
    s.once("timeout", () => done(smtpErr("TimeoutError", `sin respuesta del puerto ${port}`)));
  });
}
function startTls(c: SmtpConn, host: string): Promise<tls.TLSSocket> {
  const raw = c.sock as net.Socket;
  for (const ev of ["data", "timeout", "error", "close"]) raw.removeAllListeners(ev);
  raw.setTimeout(0);
  return new Promise((res, rej) => {
    const s = tls.connect({ socket: raw, servername: host, rejectUnauthorized: TLS_CHECK });
    s.once("secureConnect", () => res(s));
    s.once("error", rej);
  });
}
async function smtpAuth(c: SmtpConn, host: string, user: string, pw: string) {
  pw = cleanPw(host, pw);
  const auth = (c.feats.find((f) => f.startsWith("AUTH")) || "").split(/[\s=]+/);
  try {
    if (auth.includes("PLAIN") || !auth.includes("LOGIN")) {
      return await c.cmd("AUTH PLAIN " + Buffer.from(`\0${user}\0${pw}`).toString("base64"), [235]);
    }
    await c.cmd("AUTH LOGIN", [334]);
    await c.cmd(Buffer.from(user).toString("base64"), [334]);
    return await c.cmd(Buffer.from(pw).toString("base64"), [235]);
  } catch (e: any) {
    if (e.name === "SMTPResponseError") throw smtpErr("SMTPAuthenticationError", e.message, e.code);
    throw e;
  }
}
async function smtpOpen(s: Smtp) {
  const c = new SmtpConn();
  c.attach(await connectTcp(s.host, Number(s.port), s.security === "ssl"));
  const b = await c.reply(); if (b.code !== 220) throw smtpErr("SMTPResponseError", `${b.code} ${b.text}`, b.code);
  await c.ehlo();
  if (s.security === "starttls") { await c.cmd("STARTTLS", [220]); const t = await startTls(c, s.host); c.attach(t); await c.ehlo(); }
  if (s.user) await smtpAuth(c, s.host, s.user, s.password);
  return c;
}
const enc = (t: string) => (/^[\x20-\x7e]*$/.test(t) ? t : `=?UTF-8?B?${Buffer.from(t).toString("base64")}?=`);
function fromHeader(from: string) {
  const m = /^(.*)<([^>]+)>\s*$/.exec(from || "");
  return m ? { header: `${enc(m[1].trim().replace(/"/g, ""))} <${m[2].trim()}>`, addr: m[2].trim() } : { header: from, addr: from };
}
async function sendMail(to: string, subject: string, body: string, cfg?: Smtp) {
  const s = cfg || (await smtpCfg());
  if (!mailReady(s)) throw new Error("El correo no está activado en la configuración.");
  const f = fromHeader(s.from || s.user);
  const c = await smtpOpen(s);
  try {
    await c.cmd(`MAIL FROM:<${f.addr || s.user}>`, [250]);
    await c.cmd(`RCPT TO:<${to}>`, [250, 251]);
    await c.cmd("DATA", [354]);
    const b64 = Buffer.from(body.replace(/\r?\n/g, "\r\n")).toString("base64").replace(/.{76}/g, "$&\r\n");
    const msg = [
      `From: ${f.header}`, `To: <${to}>`, `Subject: ${enc(subject)}`, `Date: ${new Date().toUTCString()}`,
      `Message-ID: <${hex(12)}@suragil.pm>`, "MIME-Version: 1.0", "Content-Type: text/plain; charset=utf-8",
      "Content-Transfer-Encoding: base64", "", b64, ".",
    ].join("\r\n");
    c.send(msg);
    const r = await c.reply(); if (r.code !== 250) throw smtpErr("SMTPResponseError", `${r.code} ${r.text}`, r.code);
  } finally { c.close(); }
}

async function smtpDiag(s: Smtp): Promise<[string, boolean, string][]> {
  const out: [string, boolean, string][] = [];
  const step = async (name: string, fn: () => Promise<any>) => {
    try { const d = await fn(); out.push([name, true, String(d ?? "")]); return true; }
    catch (e: any) { out.push([name, false, `${e.name || "Error"}: ${e.message}`]); return false; }
  };
  const host = s.host || "", port = Number(s.port || 587), sec = s.security || "starttls";
  if (!(await step(`1. Resolver el nombre «${host}»`, async () => (await dns.promises.lookup(host)).address))) return out;
  const c = new SmtpConn();
  if (!(await step(`2. Conectar al puerto ${port}`, async () => { c.attach(await connectTcp(host, port, sec === "ssl")); return `puerto ${port} abierto`; }))) return out;
  try {
    if (!(await step("3. Saludo del servidor (banner y EHLO)", async () => {
      const b = await c.reply(); if (b.code !== 220) throw smtpErr("SMTPResponseError", `${b.code} ${b.text}`, b.code);
      const r = await c.ehlo(); return `${r.code} ${r.lines[0].slice(4)}`;
    }))) return out;
    if (sec === "starttls" && !(await step("4. Activar cifrado STARTTLS", async () => {
      await c.cmd("STARTTLS", [220]); const t = await startTls(c, host); c.attach(t); await c.ehlo(); return "cifrado activado";
    }))) return out;
    if (s.user) await step("5. Autenticar con usuario y clave", async () => { await smtpAuth(c, host, s.user, s.password); return "usuario y clave aceptados"; });
  } finally { c.close(); }
  return out;
}

function mailErrorText(e: any) {
  const n = e?.name || "", m = e?.message || String(e);
  if (n === "SMTPServerDisconnected")
    return `El servidor cortó la conexión (${m}). Casi siempre es la red o un cortafuegos que bloquea el puerto. Intenta con el puerto 465 y seguridad SSL.`;
  if (n === "SMTPAuthenticationError" && e.code === 534)
    return "Google exige una clave de aplicación: crea una en myaccount.google.com/apppasswords y úsala en lugar de tu clave normal.";
  if (n === "SMTPAuthenticationError")
    return "El servidor rechazó el usuario o la clave. En Gmail usa una clave de aplicación; en Microsoft 365 el administrador debe permitir SMTP autenticado.";
  if (["TimeoutError", "ECONNREFUSED", "ENOTFOUND", "ECONNRESET"].includes(n) || /ECONN|ENOTFOUND|ETIMEDOUT/.test(e?.code || ""))
    return `No hubo conexión con el servidor de correo (${m}). Revisa servidor, puerto y seguridad.`;
  return `No se pudo enviar: ${m}`;
}

// Envía en segundo plano (la respuesta no espera al servidor de correo). Devuelve true si el correo está activo.
async function queueMail(r: R, to: string, subject: string, body: string) {
  const s = await smtpCfg(r.tx);
  if (!mailReady(s)) return false;
  const job = sendMail(to, subject, body, s).catch(async (e) => {
    console.error("Error enviando correo a", to, e?.message);
    try { await saveStatus({ ok: false, at: now(), msg: `Falló un envío a ${to}: ${mailErrorText(e)}` }); } catch {}
  });
  if (typeof (r.ctx as any).waitUntil === "function") (r.ctx as any).waitUntil(job); else await job;
  return true;
}
async function notify(r: R, email: string, kind: string, subject: string, body: string) {
  try {
    const u = await r.tx.one("SELECT * FROM users WHERE email=?", email);
    if (u && getPrefs(u)[kind] !== false) await queueMail(r, email, subject, body);
  } catch (e) { console.error("Aviso no enviado", e); }
}

async function inviteMember(r: R, u: Row, scope: string, sid: number, emailIn: string, role: string): Promise<[number, boolean]> {
  const tx = r.tx; const email = (emailIn || "").trim().toLowerCase();
  if (!EMAIL_RE.test(email)) throw new ApiError(400, "Correo electrónico no válido.");
  if (email === u.email) throw new ApiError(400, "Ya tienes acceso con tu propia cuenta.");
  const ex = await tx.one("SELECT * FROM members WHERE scope=? AND scope_id=? AND email=?", scope, sid, email);
  if (ex) { await tx.run("UPDATE members SET role=? WHERE id=?", role, ex.id); return [ex.id, false]; }
  const tok = token(24);
  const row = await tx.one(
    "INSERT INTO members(scope,scope_id,email,role,status,token,invited_by,created) VALUES(?,?,?,?,?,?,?,?) RETURNING id",
    scope, sid, email, role, "pendiente", tok, u.id, now());
  const what = scope === "project"
    ? `el proyecto "${(await tx.one("SELECT name FROM projects WHERE id=?", sid))!.name}"`
    : `la tarjeta "${(await tx.one("SELECT title FROM tasks WHERE id=?", sid))!.title}"`;
  const body = `Hola,\n\n${u.name} te invitó a participar en ${what} como ${role}.\n\n` +
    `Para confirmar tu acceso abre este enlace e ingresa con este mismo correo (${email}):\n${inviteLink(r, tok)}\n\nSurAgil.pm · LBPLCM`;
  return [row!.id, await queueMail(r, email, "Invitación a colaborar en " + what + " (SurAgil.pm)", body)];
}
async function logAct(tx: Tx, u: Row, tid: number, pid: number, text: string) {
  await tx.run("INSERT INTO activity(task_id,project_id,user_id,text,created) VALUES(?,?,?,?,?)", tid, pid, u.id, text.slice(0, 300), now());
}
async function acceptToken(tx: Tx, email: string, tok: string) {
  if (!tok) return false;
  const m = await tx.one("SELECT * FROM members WHERE token=?", tok);
  if (m && m.email === email) { await tx.run("UPDATE members SET status='activo' WHERE id=?", m.id); return true; }
  return false;
}
async function linkValid(tx: Tx, tok: string) {
  const l = await tx.one("SELECT * FROM invite_links WHERE token=?", tok || "");
  if (!l) return null;
  if (l.expires && l.expires < now()) return null;
  if (l.max_uses && l.uses >= l.max_uses) return null;
  return l;
}
async function secret(tx: Tx) {
  const r = await tx.one("SELECT value FROM settings WHERE key='secret'");
  if (r) return r.value as string;
  const v = hex(32);
  await tx.run("INSERT INTO settings(key,value) VALUES('secret',?) ON CONFLICT (key) DO NOTHING", v);
  return ((await tx.one("SELECT value FROM settings WHERE key='secret'"))!.value) as string;
}
const codeHash = (sec: string, email: string, code: string) => crypto.createHash("sha256").update(`${sec}|${email}|${code}`).digest("hex");

function cleanTaskFields(b: Row) {
  const f: Row = {};
  if ("est" in b) { const v = Number(b.est || 0); if (!isFinite(v)) throw new ApiError(400, "La estimación debe ser un número de minutos."); f.est = Math.max(0, Math.min(Math.trunc(v), 600000)); }
  if ("milestone" in b) f.milestone = String(b.milestone || "").trim().slice(0, 80);
  for (const k of ["imp", "urg"]) if (k in b) f[k] = b[k] ? 1 : 0;
  if ("title" in b) f.title = (String(b.title).trim() || "Tarea sin título").slice(0, 200);
  if ("desc" in b) f.descr = String(b.desc ?? "").slice(0, 10000);
  if ("status" in b) { if (!STATUSES.includes(b.status)) throw new ApiError(400, "Estado no válido."); f.status = b.status; }
  if ("prio" in b) { if (!PRIOS.includes(b.prio)) throw new ApiError(400, "Prioridad no válida."); f.prio = b.prio; }
  for (const k of ["start", "due"]) if (k in b) { const v = String(b[k] || ""); if (v && !DATE_RE.test(v)) throw new ApiError(400, "Fecha no válida."); f[k] = v; }
  if (f.start && f.due && f.start > f.due) [f.start, f.due] = [f.due, f.start];
  if ("labels" in b) f.labels = JSON.stringify((Array.isArray(b.labels) ? b.labels : []).map((x: any) => String(x).slice(0, 40)).slice(0, 20));
  if ("check" in b) f.checklist = JSON.stringify((Array.isArray(b.check) ? b.check : []).map((x: any) => ({ t: String(x?.t ?? "").slice(0, 200), d: x?.d ? 1 : 0 })).slice(0, 100));
  return f;
}
const COLS = new Set(["title", "descr", "status", "prio", "start", "due", "labels", "checklist", "assignee", "updated", "est", "milestone", "project_id", "imp", "urg"]);
async function updateTask(tx: Tx, id: number, f: Row) {
  const keys = Object.keys(f).filter((k) => COLS.has(k));
  if (!keys.length) return;
  await tx.run(`UPDATE tasks SET ${keys.map((k) => `${k}=?`).join(",")} WHERE id=?`, ...keys.map((k) => f[k]), id);
}
async function ensureAssigneeAccess(r: R, u: Row, pid: number, tid: number, email: string, roleActor: string | null) {
  const tx = r.tx;
  if (!email) return null;
  if (!EMAIL_RE.test(email)) throw new ApiError(400, "Correo del responsable no válido.");
  if (email === u.email) return null;
  const ow = await tx.one("SELECT u.email FROM projects p JOIN users u ON u.id=p.owner_id WHERE p.id=?", pid);
  if (ow && ow.email === email) return null;
  if (await tx.one("SELECT 1 FROM users WHERE email=? AND is_admin=1", email)) return null;
  if (await tx.one("SELECT 1 FROM members WHERE email=? AND ((scope='project' AND scope_id=?) OR (scope='task' AND scope_id=?))", email, pid, tid)) return null;
  if (roleActor !== "gestor") throw new ApiError(403, "El responsable debe tener acceso al proyecto. Pide a un gestor que lo invite.");
  return inviteMember(r, u, "task", tid, email, "colaborador");
}
const needAdmin = (u: Row) => { if (!u.is_admin) throw new ApiError(403, "Solo la administración puede configurar el correo."); };
const PROVIDERS: Record<string, [string, [number, string][]]> = {
  gmail: ["smtp.gmail.com", [[587, "starttls"], [465, "ssl"]]],
  m365: ["smtp.office365.com", [[587, "starttls"]]],
  outlook: ["smtp-mail.outlook.com", [[587, "starttls"]]],
};
function diagAdvice(steps: [string, boolean, string][], prov: string) {
  const bad = steps.find((x) => !x[1]); if (!bad) return "";
  const [n, , d] = bad;
  if (n.startsWith("1.")) return "No se encontró el servidor: revisa el nombre del servidor de correo.";
  if (n.startsWith("2.") || n.startsWith("3.")) return "No hubo conexión con el servidor de correo por ese puerto. Prueba el puerto 465 con SSL.";
  if (n.startsWith("4.")) return "Falló el cifrado. Cambia la seguridad o el puerto (587 con STARTTLS, 465 con SSL).";
  if (d.includes("534") || d.includes("Application-specific")) return "Google exige una clave de aplicación. Créala en myaccount.google.com/apppasswords (requiere verificación en dos pasos).";
  if (prov === "gmail") return "Gmail rechazó el correo o la clave. Usa una clave de aplicación de 16 letras, no tu clave normal: actívala en myaccount.google.com/apppasswords (requiere verificación en dos pasos).";
  if (prov === "m365" || prov === "outlook") return "Microsoft rechazó el acceso. Revisa la clave y pide al administrador habilitar «SMTP autenticado» para esta cuenta.";
  return "El servidor rechazó el usuario o la clave.";
}
async function pendingCount(tx: Tx) { return (await tx.one("SELECT COUNT(*)::int AS n FROM members WHERE status='pendiente'"))!.n as number; }
const int = (v: any) => { const n = Number.parseInt(String(v ?? ""), 10); if (!Number.isFinite(n)) throw new ApiError(400, "Solicitud no válida."); return n; };

// ---------- rutas ----------
type H = (r: R) => Promise<any>;
const SESSION: unique symbol = Symbol("session");
const withCookie = (body: Row, tok: string) => ({ body, [SESSION]: tok });

const routes: [string, RegExp, H, boolean][] = [];
const route = (m: string, p: string, f: H, auth = true) => routes.push([m, new RegExp("^" + p + "$"), f, auth]);

route("GET", "/api/status", async (r) => {
  const n = (await r.tx.one("SELECT COUNT(*)::int AS n FROM users"))!.n;
  return { needs_setup: n === 0 && !CFG.admin_emails.length, open_registration: CFG.open_registration, version: VERSION,
    registration_domains: CFG.registration_domains, admin_locked: !!CFG.admin_emails.length, hosted: "netlify" };
}, false);

route("POST", "/api/register", async (r) => {
  const b = r.body, tx = r.tx;
  const email = String(b.email || "").trim().toLowerCase(), name = String(b.name || "").trim(), pw = String(b.password || "");
  if (!EMAIL_RE.test(email) || !name || pw.length < 8) throw new ApiError(400, "Completa nombre, un correo válido y una clave de al menos 8 caracteres.");
  if (await tx.one("SELECT 1 FROM users WHERE email=?", email)) throw new ApiError(409, "Ya existe una cuenta con ese correo. Ingresa con tu clave.");
  await rateLimit(r, "register");
  const n = (await tx.one("SELECT COUNT(*)::int AS n FROM users"))!.n;
  const admins = CFG.admin_emails, doms = CFG.registration_domains;
  const openOk = CFG.open_registration && (!doms.length || doms.includes(email.split("@")[1]));
  const ok = (n === 0 && !admins.length) || admins.includes(email) || openOk;
  if (!ok) {
    let inv: any = await tx.one("SELECT 1 FROM members WHERE token=? AND email=?", String(b.invite || ""), email);
    if (!inv && b.join) inv = await linkValid(tx, String(b.join));
    if (!inv) {
      if (CFG.open_registration && doms.length) throw new ApiError(403, "El registro está abierto solo para correos " + doms.map((d) => "@" + d).join(", ") + ", o con una invitación.", true);
      throw new ApiError(403, "Solo puedes crear una cuenta con el correo al que llegó una invitación.", true);
    }
  }
  const uid = await makeUser(tx, email, name.slice(0, 80), pw, admins.length ? admins.includes(email) : n === 0);
  const accepted = await acceptToken(tx, email, String(b.invite || ""));
  return withCookie({ ok: true, accepted }, await newSession(tx, uid));
}, false);

route("POST", "/api/login", async (r) => {
  await rateLimit(r, "login");
  const tx = r.tx, email = String(r.body.email || "").trim().toLowerCase();
  const u = await tx.one("SELECT * FROM users WHERE email=?", email);
  if (!u || !same(hashPw(String(r.body.password || ""), u.salt), u.pass_hash)) { await sleep(1000); throw new ApiError(401, "Correo o clave incorrectos.", true); }
  if (CFG.admin_emails.includes(email) && !u.is_admin) await tx.run("UPDATE users SET is_admin=1 WHERE id=?", u.id);
  const accepted = await acceptToken(tx, email, String(r.body.invite || ""));
  return withCookie({ ok: true, accepted }, await newSession(tx, u.id));
}, false);

route("POST", "/api/password/forgot", async (r) => {
  await rateLimit(r, "forgot");
  const tx = r.tx, email = String(r.body.email || "").trim().toLowerCase();
  if (!EMAIL_RE.test(email)) throw new ApiError(400, "Escribe un correo válido.");
  if (!mailReady(await smtpCfg(tx))) return { ok: false, smtp: false, hosted: true };
  const u = await tx.one("SELECT name FROM users WHERE email=?", email);
  const prev = await tx.one("SELECT sent FROM pw_resets WHERE email=?", email);
  if (u && !(prev && prev.sent && now() - prev.sent < 60)) {
    const code = String(crypto.randomInt(0, 1000000)).padStart(6, "0");
    await tx.run(`INSERT INTO pw_resets(email,code_hash,expires,attempts,sent) VALUES(?,?,?,0,?)
      ON CONFLICT (email) DO UPDATE SET code_hash=EXCLUDED.code_hash, expires=EXCLUDED.expires, attempts=0, sent=EXCLUDED.sent`,
      email, codeHash(await secret(tx), email, code), now() + 15 * 60, now());
    const link = `${publicBase(r)}/?reset=1&email=${encodeURIComponent(email)}`;
    await queueMail(r, email, `Código para restablecer tu clave: ${code} (SurAgil.pm)`,
      `Hola ${u.name},\n\nTu código para crear una clave nueva en SurAgil.pm es:\n\n    ${code}\n\nVence en 15 minutos. Escríbelo en la pantalla de ingreso, o abre:\n${link}\n\nSi no lo pediste, ignora este mensaje: tu clave actual sigue igual.\n\nSurAgil.pm · LBPLCM`);
  }
  return { ok: true, smtp: true }; // misma respuesta exista o no la cuenta
}, false);

route("POST", "/api/password/reset", async (r) => {
  await rateLimit(r, "reset");
  const tx = r.tx, email = String(r.body.email || "").trim().toLowerCase();
  const code = String(r.body.code || "").replace(/\D/g, ""), pw = String(r.body.password || "");
  if (pw.length < 8) throw new ApiError(400, "La clave nueva debe tener al menos 8 caracteres.");
  const row = await tx.one("SELECT * FROM pw_resets WHERE email=?", email);
  if (!row || row.expires < now()) throw new ApiError(400, "El código venció o no existe. Pide uno nuevo.");
  if (row.attempts >= 5) throw new ApiError(429, "Demasiados intentos. Pide un código nuevo.");
  if (!same(row.code_hash, codeHash(await secret(tx), email, code))) {
    await tx.run("UPDATE pw_resets SET attempts=attempts+1 WHERE email=?", email);
    await sleep(500);
    throw new ApiError(400, `Código incorrecto. Te quedan ${4 - row.attempts} intento(s).`, true);
  }
  const u = await tx.one("SELECT * FROM users WHERE email=?", email);
  if (!u) throw new ApiError(400, "El código venció o no existe. Pide uno nuevo.");
  const salt = hex(16);
  await tx.run("UPDATE users SET salt=?, pass_hash=? WHERE id=?", salt, hashPw(pw, salt), u.id);
  await tx.run("DELETE FROM sessions WHERE user_id=?", u.id);
  await tx.run("DELETE FROM pw_resets WHERE email=?", email);
  return withCookie({ ok: true }, await newSession(tx, u.id));
}, false);

route("POST", "/api/logout", async (r) => {
  if (r.cookie) await r.tx.run("DELETE FROM sessions WHERE token=?", r.cookie);
  return withCookie({ ok: true }, "CLEAR");
});
route("GET", "/api/bootstrap", async (r) => bootstrap(r, r.user!));
route("GET", "/api/export", async (r) => {
  const out: Row = await bootstrap(r, r.user!);
  out.exported = new Date().toISOString().slice(0, 19);
  if (r.user!.is_admin) out.users = await r.tx.all("SELECT id,email,name,is_admin,created FROM users");
  return out;
});

route("POST", "/api/projects", async (r) => {
  const f = cleanProjectFields({ ...r.body, name: r.body.name || "" });
  const row = await r.tx.one("INSERT INTO projects(name,color,description,owner_id,created,method,stages,wip) VALUES(?,?,?,?,?,?,?,?) RETURNING id",
    f.name, f.color ?? "#0357DD", f.description ?? "", r.user!.id, now(), f.method ?? "kanban", f.stages ?? "", f.wip ?? 0);
  return { id: row!.id };
});
route("PATCH", "/api/projects/(\\d+)", async (r) => {
  const pid = int(r.m[1]); need(await projectRole(r.tx, r.user!, pid), "gestor");
  const f = cleanProjectFields(r.body), keys = Object.keys(f);
  if (keys.length) await r.tx.run(`UPDATE projects SET ${keys.map((k) => `${k}=?`).join(",")} WHERE id=?`, ...keys.map((k) => f[k]), pid);
  return { ok: true };
});
route("DELETE", "/api/projects/(\\d+)", async (r) => {
  const tx = r.tx, pid = int(r.m[1]); need(await projectRole(tx, r.user!, pid), "gestor");
  const ids = (await tx.all("SELECT id FROM tasks WHERE project_id=?", pid)).map((x) => x.id);
  if (ids.length) {
    await tx.run("DELETE FROM comments WHERE task_id = ANY(?)", ids);
    await tx.run("DELETE FROM members WHERE scope='task' AND scope_id = ANY(?)", ids);
  }
  await tx.run("DELETE FROM tasks WHERE project_id=?", pid);
  await tx.run("DELETE FROM members WHERE scope='project' AND scope_id=?", pid);
  await tx.run("DELETE FROM invite_links WHERE project_id=?", pid);
  await tx.run("DELETE FROM projects WHERE id=?", pid);
  return { ok: true };
});
route("GET", "/api/projects/(\\d+)/export", async (r) => {
  const tx = r.tx, pid = int(r.m[1]); need(await projectRole(tx, r.user!, pid), "gestor");
  const p = await tx.one("SELECT name,color,description,method,stages,wip FROM projects WHERE id=?", pid);
  const tasks = [];
  for (const t of await tx.all("SELECT * FROM tasks WHERE project_id=? ORDER BY id", pid)) {
    const cms = (await tx.all("SELECT c.text,c.created,u.name FROM comments c JOIN users u ON u.id=c.user_id WHERE task_id=? ORDER BY c.created", t.id))
      .map((x) => ({ name: x.name, text: x.text, at: x.created }));
    tasks.push(taskDict(t, "gestor", cms));
  }
  return { project: p, tasks, exported: new Date().toISOString().slice(0, 19) };
});
route("POST", "/api/projects/(\\d+)/duplicate", async (r) => {
  const tx = r.tx, pid = int(r.m[1]); need(await projectRole(tx, r.user!, pid), "gestor");
  const p = (await tx.one("SELECT * FROM projects WHERE id=?", pid))!;
  const np = (await tx.one("INSERT INTO projects(name,color,description,owner_id,created,method,stages,wip) VALUES(?,?,?,?,?,?,?,?) RETURNING id",
    (p.name + " (copia)").slice(0, 120), p.color, p.description, r.user!.id, now(), p.method, p.stages, p.wip))!.id;
  for (const t of await tx.all("SELECT * FROM tasks WHERE project_id=? ORDER BY id", pid))
    await tx.run(`INSERT INTO tasks(project_id,title,descr,status,prio,start,due,labels,checklist,created,updated,est,milestone,imp,urg)
      VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)`, np, t.title, t.descr, r.body.reset === false ? t.status : "todo", t.prio, t.start, t.due,
      t.labels, JSON.stringify(jl(t.checklist).map((x: Row) => ({ ...x, d: 0 }))), now(), now(), t.est, t.milestone, t.imp, t.urg);
  return { id: np };
});

route("POST", "/api/tasks", async (r) => {
  const tx = r.tx, u = r.user!, pid = int(r.body.project_id || 0);
  const role = await projectRole(tx, u, pid); need(role, "colaborador");
  const f = cleanTaskFields(r.body); f.title ??= "Tarea sin título";
  const assignee = String(r.body.assignee || "").trim().toLowerCase();
  const tid = (await tx.one(`INSERT INTO tasks(project_id,title,descr,status,prio,start,due,labels,checklist,assignee,created,updated,est,milestone,imp,urg)
    VALUES(?,?,?,?,?,?,?,?,?,'',?,?,?,?,?,?) RETURNING id`, pid, f.title, f.descr ?? "", f.status ?? "todo", f.prio ?? "media",
    f.start ?? "", f.due ?? "", f.labels ?? "[]", f.checklist ?? "[]", now(), now(), f.est ?? 0, f.milestone ?? "", f.imp ?? 0, f.urg ?? 0))!.id;
  await logAct(tx, u, tid, pid, `creó «${f.title}»`);
  let info = null;
  if (assignee) {
    info = await ensureAssigneeAccess(r, u, pid, tid, assignee, role);
    await tx.run("UPDATE tasks SET assignee=? WHERE id=?", assignee, tid);
  }
  return { id: tid, invited: !!info };
});
route("PATCH", "/api/tasks/(\\d+)", async (r) => {
  const tx = r.tx, u = r.user!, t = await getTask(tx, int(r.m[1]));
  const role = await taskRole(tx, u, t); need(role, "colaborador");
  const f = cleanTaskFields(r.body);
  if ("project_id" in r.body && int(r.body.project_id) !== t.project_id) {
    need(await projectRole(tx, u, int(r.body.project_id)), "colaborador");
    need(await projectRole(tx, u, t.project_id), "colaborador");
    f.project_id = int(r.body.project_id);
  }
  let info = null;
  if ("assignee" in r.body) {
    const a = String(r.body.assignee || "").trim().toLowerCase();
    if (a !== t.assignee) {
      info = await ensureAssigneeAccess(r, u, f.project_id ?? t.project_id, t.id, a, role);
      if (a && a !== u.email && !info)
        await notify(r, a, "n_assign", `Te asignaron «${t.title}» (SurAgil.pm)`, `${u.name} te asignó la tarea «${t.title}».\n\n${publicBase(r)}/`);
    }
    f.assignee = a;
  }
  if (f.status && f.status !== t.status) {
    const lab: Row = { todo: "Por hacer", doing: "En curso", review: "En revisión", done: "Hecho" };
    await logAct(tx, u, t.id, t.project_id, `movió «${t.title}» a ${lab[f.status] || f.status}`);
  }
  if (f.assignee && f.assignee !== t.assignee) await logAct(tx, u, t.id, t.project_id, `asignó «${t.title}» a ${f.assignee}`);
  if (Object.keys(f).length) { f.updated = now(); await updateTask(tx, t.id, f); }
  return { ok: true, invited: !!info };
});
route("DELETE", "/api/tasks/(\\d+)", async (r) => {
  const tx = r.tx, t = await getTask(tx, int(r.m[1]));
  need(await projectRole(tx, r.user!, t.project_id), "gestor");
  await tx.run("DELETE FROM comments WHERE task_id=?", t.id);
  await tx.run("DELETE FROM members WHERE scope='task' AND scope_id=?", t.id);
  await tx.run("DELETE FROM tasks WHERE id=?", t.id);
  return { ok: true };
});
route("POST", "/api/tasks/(\\d+)/comments", async (r) => {
  const tx = r.tx, u = r.user!, t = await getTask(tx, int(r.m[1]));
  need(await taskRole(tx, u, t), "colaborador");
  const text = String(r.body.text || "").trim();
  if (!text) throw new ApiError(400, "El comentario está vacío.");
  await tx.run("INSERT INTO comments(task_id,user_id,text,created) VALUES(?,?,?,?)", t.id, u.id, text.slice(0, 4000), now());
  await logAct(tx, u, t.id, t.project_id, `comentó en «${t.title}»`);
  const link = publicBase(r) + "/";
  if (t.assignee && t.assignee !== u.email)
    await notify(r, t.assignee, "n_comment", `Nuevo comentario en «${t.title}» (SurAgil.pm)`, `${u.name} comentó en «${t.title}»:\n\n${text.slice(0, 500)}\n\n${link}`);
  for (const un of new Set([...text.matchAll(/@([A-Za-z0-9_.-]{3,30})/g)].map((x) => x[1]))) {
    const m = await tx.one("SELECT * FROM users WHERE lower(username)=lower(?)", un);
    if (m && m.email !== u.email && (await taskRole(tx, m, t)))
      await notify(r, m.email, "n_mention", `${u.name} te mencionó en «${t.title}» (SurAgil.pm)`, `${u.name} te mencionó:\n\n${text.slice(0, 500)}\n\n${link}`);
  }
  return { ok: true };
});
route("POST", "/api/tasks/(\\d+)/time", async (r) => {
  const tx = r.tx, t = await getTask(tx, int(r.m[1]));
  need(await taskRole(tx, r.user!, t), "colaborador");
  const s = Number(r.body.seconds || 0);
  if (!(s > 0 && s <= 86400 * 2)) throw new ApiError(400, "Tiempo no válido.");
  await tx.run(`UPDATE tasks SET "time"=COALESCE("time",0)+? WHERE id=?`, s, t.id);
  return { ok: true };
});

// correo del sistema
route("GET", "/api/settings/mail", async (r) => {
  needAdmin(r.user!);
  const s = await smtpCfg(r.tx), st = await r.tx.one("SELECT value FROM settings WHERE key='smtp_status'");
  return {
    enabled: !!s.enabled, host: s.host || "", port: s.port || 587, security: s.security || "starttls", user: s.user || "", from: s.from || "",
    has_password: !!s.password, saved_in_app: !!(await r.tx.one("SELECT 1 FROM settings WHERE key='smtp'")),
    provider: s.provider || (/gmail/.test(s.host || "") ? "gmail" : /office365/.test(s.host || "") ? "m365" : s.host ? "otro" : "gmail"),
    status: st ? JSON.parse(st.value) : {}, pending: await pendingCount(r.tx),
  };
});
route("POST", "/api/settings/mail", async (r) => {
  needAdmin(r.user!);
  const b = r.body, cur = await smtpCfg(r.tx);
  const host = String(b.host || "").trim().slice(0, 200), port = Number(b.port || 587), sec = b.security || "starttls", enabled = !!b.enabled;
  if (!(port >= 1 && port <= 65535) || !["starttls", "ssl", "none"].includes(sec)) throw new ApiError(400, "Puerto o seguridad no válidos.");
  if (enabled && !host) throw new ApiError(400, "Escribe el servidor SMTP para activar el correo.");
  const user = String(b.user || "").trim().slice(0, 200);
  let pw = b.password == null || b.password === "" ? cur.password || "" : String(b.password);
  if (b.clear_password) pw = "";
  await saveSmtp(r.tx, { enabled, host, port, security: sec, user, password: pw, from: String(b.from || "").trim().slice(0, 300) || user, provider: cur.provider });
  return { ok: true };
});
route("POST", "/api/settings/mail/diag", async (r) => {
  needAdmin(r.user!);
  const s = await smtpCfg(r.tx);
  if (!s.host) throw new ApiError(400, "Escribe primero el servidor SMTP y guarda.");
  return { steps: (await smtpDiag(s)).map(([name, ok, detail]) => ({ name, ok, detail })) };
});
route("POST", "/api/settings/mail/test", async (r) => {
  needAdmin(r.user!);
  const to = String(r.body.to || r.user!.email).trim();
  if (!EMAIL_RE.test(to)) throw new ApiError(400, "Correo de destino no válido.");
  try { await sendMail(to, "Prueba de correo (SurAgil.pm)", "Si lees esto, SurAgil.pm ya puede enviar invitaciones por correo.", await smtpCfg(r.tx)); }
  catch (e) { throw new ApiError(400, mailErrorText(e)); }
  return { ok: true, to };
});
route("POST", "/api/settings/mail/connect", async (r) => {
  needAdmin(r.user!);
  const b = r.body, prov = b.provider || "gmail", cur = await smtpCfg(r.tx);
  const user = String(b.user || "").trim().toLowerCase().slice(0, 200);
  if (!EMAIL_RE.test(user)) throw new ApiError(400, "Escribe el correo de la cuenta que enviará los mensajes.");
  let pw = String(b.password || "");
  if (!pw && cur.user === user) pw = cur.password || "";
  if (!pw) throw new ApiError(400, "Escribe la clave (en Gmail, la clave de aplicación).");
  let host: string, tries: [number, string][];
  if (PROVIDERS[prov]) [host, tries] = PROVIDERS[prov];
  else {
    host = String(b.host || "").trim().slice(0, 200);
    if (!host) throw new ApiError(400, "Escribe el servidor SMTP.");
    const port = Number(b.port || 587); if (!Number.isFinite(port)) throw new ApiError(400, "El puerto debe ser un número.");
    tries = [[port, ["starttls", "ssl", "none"].includes(b.security) ? b.security : "starttls"]];
  }
  const name = (String(b.from_name || "").trim() || "SurAgil.pm LBPLCM").slice(0, 80).replace(/[<>]/g, "");
  const cfg: Smtp = { enabled: true, host, user, password: cleanPw(host, pw), from: `${name} <${user}>`, port: 587, security: "starttls" };
  const attempts = []; let steps: [string, boolean, string][] = [];
  for (const [port, sec] of tries) {
    cfg.port = port; cfg.security = sec;
    steps = await smtpDiag(cfg);
    attempts.push({ port, security: sec, steps: steps.map(([n, ok, d]) => ({ name: n, ok, detail: d })) });
    const bad = steps.find((x) => !x[1]);
    if (!bad || !/^[234]\./.test(bad[0])) break; // otro puerto solo ayuda si falla la conexión, no la clave
  }
  let ok = !steps.find((x) => !x[1]), sent = false, err = "";
  const to = String(b.to || r.user!.email).trim();
  if (ok) {
    try {
      await sendMail(to, "SurAgil.pm ya puede enviar correos", `Hola,\n\nEl correo de SurAgil.pm quedó conectado con ${user}.\nDesde ahora las invitaciones y avisos llegan solos.\n\nSurAgil.pm · LBPLCM`, cfg);
      sent = true;
    } catch (e) { ok = false; err = mailErrorText(e); }
  }
  const advice = ok ? "" : err || diagAdvice(steps, prov);
  cfg.enabled = ok || !!b.keep_enabled; cfg.provider = prov;
  await saveSmtp(r.tx, cfg);
  await saveStatus({ ok, at: now(), msg: ok ? `Conectado con ${user}` : advice, provider: prov }, r.tx);
  return { ok, sent, to, advice, attempts, port: cfg.port, security: cfg.security, pending: await pendingCount(r.tx) };
});
route("POST", "/api/settings/mail/resend-pending", async (r) => {
  needAdmin(r.user!);
  const tx = r.tx;
  if (!(await smtpCfg(tx)).enabled) throw new ApiError(400, "Primero conecta el correo.");
  let sent = 0, failed = 0;
  for (const m of await tx.all("SELECT * FROM members WHERE status='pendiente'")) {
    const what = m.scope === "project"
      ? `el proyecto «${(await tx.one("SELECT name FROM projects WHERE id=?", m.scope_id))?.name || ""}»`
      : `la tarjeta «${(await tx.one("SELECT title FROM tasks WHERE id=?", m.scope_id))?.title || ""}»`;
    const inv = await tx.one("SELECT name FROM users WHERE id=?", m.invited_by);
    const body = `Hola,\n\n${inv ? inv.name : "La dirección"} te invitó a participar en ${what} como ${m.role}.\n\nPara confirmar tu acceso abre este enlace e ingresa con este mismo correo (${m.email}):\n${inviteLink(r, m.token)}\n\nSurAgil.pm · LBPLCM`;
    if (await queueMail(r, m.email, `Invitación a colaborar en ${what} (SurAgil.pm)`, body)) sent++; else failed++;
  }
  return { sent, failed };
});

// miembros e invitaciones
async function memberManagerCheck(r: R, m: Row) {
  const pid = m.scope === "project" ? m.scope_id : (await getTask(r.tx, m.scope_id)).project_id;
  need(await projectRole(r.tx, r.user!, pid), "gestor");
}
route("POST", "/api/members", async (r) => {
  const tx = r.tx, b = r.body, scope = b.scope, sid = int(b.scope_id || 0), role = b.role;
  if (scope === "project") { need(await projectRole(tx, r.user!, sid), "gestor"); if (!PROJECT_ROLES.includes(role)) throw new ApiError(400, "Rol no válido."); }
  else if (scope === "task") { const t = await getTask(tx, sid); need(await projectRole(tx, r.user!, t.project_id), "gestor"); if (!TASK_ROLES.includes(role)) throw new ApiError(400, "Rol no válido."); }
  else throw new ApiError(400, "Ámbito no válido.");
  const [mid, emailed] = await inviteMember(r, r.user!, scope, sid, b.email, role);
  const tok = (await tx.one("SELECT token FROM members WHERE id=?", mid))!.token;
  return { id: mid, emailed, link: inviteLink(r, tok), smtp: !!(await smtpCfg(tx)).enabled };
});
route("PATCH", "/api/members/(\\d+)", async (r) => {
  const m = await r.tx.one("SELECT * FROM members WHERE id=?", int(r.m[1])); if (!m) throw new ApiError(404, "No existe.");
  await memberManagerCheck(r, m);
  if (!(m.scope === "project" ? PROJECT_ROLES : TASK_ROLES).includes(r.body.role)) throw new ApiError(400, "Rol no válido.");
  await r.tx.run("UPDATE members SET role=? WHERE id=?", r.body.role, m.id);
  return { ok: true };
});
route("DELETE", "/api/members/(\\d+)", async (r) => {
  const m = await r.tx.one("SELECT * FROM members WHERE id=?", int(r.m[1])); if (!m) throw new ApiError(404, "No existe.");
  if (m.email !== r.user!.email) await memberManagerCheck(r, m);
  await r.tx.run("DELETE FROM members WHERE id=?", m.id);
  if (m.scope === "task") await r.tx.run("UPDATE tasks SET assignee='' WHERE id=? AND assignee=?", m.scope_id, m.email);
  return { ok: true };
});
route("POST", "/api/members/(\\d+)/resend", async (r) => {
  const m = await r.tx.one("SELECT * FROM members WHERE id=?", int(r.m[1])); if (!m) throw new ApiError(404, "No existe.");
  await memberManagerCheck(r, m);
  const link = inviteLink(r, m.token);
  return { emailed: await queueMail(r, m.email, "Recordatorio de invitación (SurAgil.pm)", `Hola,\n\nTe recordamos tu invitación a SurAgil.pm. Confirma tu acceso aquí:\n${link}\n`), link };
});
async function accept(r: R, m: Row) {
  if (m.email !== r.user!.email) throw new ApiError(403, `Esta invitación es para ${m.email}. Ingresa con ese correo.`);
  await r.tx.run("UPDATE members SET status='activo' WHERE id=?", m.id);
  return { ok: true };
}
route("POST", "/api/members/(\\d+)/accept", async (r) => {
  const m = await r.tx.one("SELECT * FROM members WHERE id=?", int(r.m[1])); if (!m) throw new ApiError(404, "No existe.");
  return accept(r, m);
});
route("GET", "/api/invite/([\\w-]+)", async (r) => {
  const tx = r.tx, m = await tx.one("SELECT * FROM members WHERE token=?", r.m[1]);
  if (!m) throw new ApiError(404, "La invitación no existe o fue anulada.");
  const what = m.scope === "project"
    ? "Proyecto: " + ((await tx.one("SELECT name FROM projects WHERE id=?", m.scope_id))?.name || "")
    : "Tarjeta: " + ((await tx.one("SELECT title FROM tasks WHERE id=?", m.scope_id))?.title || "");
  const inv = await tx.one("SELECT name FROM users WHERE id=?", m.invited_by);
  return { what, role: m.role, email: m.email, status: m.status, by: inv ? inv.name : "", has_account: !!(await tx.one("SELECT 1 FROM users WHERE email=?", m.email)) };
}, false);
route("POST", "/api/invite/([\\w-]+)/accept", async (r) => {
  const m = await r.tx.one("SELECT * FROM members WHERE token=?", r.m[1]);
  if (!m) throw new ApiError(404, "La invitación no existe o fue anulada.");
  return accept(r, m);
});

// perfil
route("PATCH", "/api/profile", async (r) => {
  const tx = r.tx, u = r.user!, b = r.body, f: Row = {};
  if ("name" in b) { const n = String(b.name).trim().slice(0, 80); if (!n) throw new ApiError(400, "El nombre no puede estar vacío."); f.name = n; }
  if ("username" in b) {
    const un = String(b.username || "").trim().replace(/^@+/, "");
    if (un) {
      if (!USER_RE.test(un)) throw new ApiError(400, "El usuario admite letras, números, punto, guion y guion bajo (3 a 30).");
      if (await tx.one("SELECT 1 FROM users WHERE lower(username)=lower(?) AND id<>?", un, u.id)) throw new ApiError(409, "Ese nombre de usuario ya está en uso.");
    }
    f.username = un;
  }
  for (const [k, n] of [["job", 80], ["company", 80], ["bio", 300]] as [string, number][]) if (k in b) f[k] = String(b[k] || "").trim().slice(0, n);
  if ("avatar" in b) {
    const a = String(b.avatar || "");
    if (a && (a.length > 150_000 || !AVATAR_RE.test(a))) throw new ApiError(400, "Imagen no válida o demasiado grande.");
    f.avatar = a;
  }
  if (b.prefs && typeof b.prefs === "object") {
    const cur = getPrefs(u), nw = b.prefs;
    for (const k of ["time12", "dark", "n_assign", "n_comment", "n_mention"]) if (k in nw) cur[k] = !!nw[k];
    if ([0, 1, 6].includes(nw.week_start)) cur.week_start = nw.week_start;
    if (["full", "first"].includes(nw.name_display)) cur.name_display = nw.name_display;
    f.prefs = JSON.stringify(cur);
  }
  const keys = Object.keys(f);
  if (keys.length) await tx.run(`UPDATE users SET ${keys.map((k) => `${k}=?`).join(",")} WHERE id=?`, ...keys.map((k) => f[k]), u.id);
  return { ok: true };
});
route("POST", "/api/profile/password", async (r) => {
  const u = r.user!;
  if (!same(hashPw(String(r.body.current || ""), u.salt), u.pass_hash)) { await sleep(1000); throw new ApiError(403, "La clave actual no coincide."); }
  const nw = String(r.body.new || "");
  if (nw.length < 8) throw new ApiError(400, "La clave nueva debe tener al menos 8 caracteres.");
  const salt = hex(16);
  await r.tx.run("UPDATE users SET salt=?, pass_hash=? WHERE id=?", salt, hashPw(nw, salt), u.id);
  await r.tx.run("DELETE FROM sessions WHERE user_id=? AND token<>?", u.id, r.cookie);
  return { ok: true };
});
route("POST", "/api/users/search", async (r) => {
  const tx = r.tx, u = r.user!, q = String(r.body.q || "").trim().toLowerCase();
  if (q.length < 2) return { users: [] };
  let rows: Row[];
  if (u.is_admin) rows = await tx.all("SELECT email,name,username FROM users");
  else {
    rows = await tx.all(`SELECT DISTINCT x.email, x.name, x.username FROM users x WHERE x.email IN (
        SELECT o.email FROM projects p JOIN users o ON o.id=p.owner_id WHERE p.id IN (
          SELECT id FROM projects WHERE owner_id=? UNION SELECT scope_id FROM members WHERE scope='project' AND status='activo' AND email=?)
        UNION SELECT m.email FROM members m WHERE m.scope='project' AND m.status='activo' AND m.scope_id IN (
          SELECT id FROM projects WHERE owner_id=? UNION SELECT scope_id FROM members WHERE scope='project' AND status='activo' AND email=?))`,
      u.id, u.email, u.id, u.email);
  }
  const out = rows.filter((x) => x.email !== u.email && `${x.email} ${x.name} ${x.username || ""}`.toLowerCase().includes(q))
    .map((x) => ({ email: x.email, name: x.name, username: x.username || "" }));
  return { users: out.slice(0, 8) };
});

// enlaces de invitación
route("POST", "/api/projects/(\\d+)/links", async (r) => {
  const pid = int(r.m[1]); need(await projectRole(r.tx, r.user!, pid), "gestor");
  const role = r.body.role;
  if (!["colaborador", "lector"].includes(role)) throw new ApiError(400, "El enlace solo puede dar rol de colaborador o lector.");
  const days = Math.max(1, Math.min(int(r.body.days || 7), 90)), mx = Math.max(0, Math.min(int(r.body.max_uses || 0), 500));
  const tok = token(24);
  await r.tx.run("INSERT INTO invite_links(project_id,role,token,created_by,created,expires,max_uses) VALUES(?,?,?,?,?,?,?)",
    pid, role, tok, r.user!.id, now(), now() + days * 86400, mx);
  return { token: tok, url: `${publicBase(r)}/?join=${tok}` };
});
route("DELETE", "/api/links/(\\d+)", async (r) => {
  const l = await r.tx.one("SELECT * FROM invite_links WHERE id=?", int(r.m[1])); if (!l) throw new ApiError(404, "No existe.");
  need(await projectRole(r.tx, r.user!, l.project_id), "gestor");
  await r.tx.run("DELETE FROM invite_links WHERE id=?", l.id);
  return { ok: true };
});
route("GET", "/api/join/([\\w-]+)", async (r) => {
  const l = await linkValid(r.tx, r.m[1]); if (!l) throw new ApiError(404, "El enlace venció, se agotó o fue anulado.");
  const p = await r.tx.one("SELECT name FROM projects WHERE id=?", l.project_id), by = await r.tx.one("SELECT name FROM users WHERE id=?", l.created_by);
  return { what: "Proyecto: " + (p?.name || ""), role: l.role, by: by ? by.name : "" };
}, false);
route("POST", "/api/join/([\\w-]+)", async (r) => {
  await rateLimit(r, "join");
  const tx = r.tx, u = r.user!, l = await linkValid(tx, r.m[1]);
  if (!l) throw new ApiError(404, "El enlace venció, se agotó o fue anulado.", true);
  const cur = await projectRole(tx, u, l.project_id);
  if (cur === "gestor" || cur === "colaborador" || (cur === "lector" && l.role === "lector")) return { ok: true, project_id: l.project_id };
  const ex = await tx.one("SELECT id FROM members WHERE scope='project' AND scope_id=? AND email=?", l.project_id, u.email);
  if (ex) await tx.run("UPDATE members SET role=?, status='activo' WHERE id=?", l.role, ex.id);
  else await tx.run("INSERT INTO members(scope,scope_id,email,role,status,token,invited_by,created) VALUES('project',?,?,?,'activo',?,?,?)",
    l.project_id, u.email, l.role, token(24), l.created_by, now());
  await tx.run("UPDATE invite_links SET uses=uses+1 WHERE id=?", l.id);
  await logAct(tx, u, 0, l.project_id, "se unió al proyecto por enlace de invitación");
  return { ok: true, project_id: l.project_id };
});

// ---------- manejador HTTP ----------
const SEC_HEADERS: Record<string, string> = {
  "Content-Type": "application/json; charset=utf-8", "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
  "Referrer-Policy": "same-origin", "X-Frame-Options": "DENY",
};
function json(code: number, obj: any, cookie?: string, secure = true) {
  const h = new Headers(SEC_HEADERS);
  const sec = secure ? "; Secure" : "";
  if (cookie === "CLEAR") h.append("Set-Cookie", `rumbo_sid=; Path=/; Max-Age=0; HttpOnly; SameSite=Lax${sec}`);
  else if (cookie) h.append("Set-Cookie", `rumbo_sid=${cookie}; Path=/; Max-Age=${30 * 86400}; HttpOnly; SameSite=Lax${sec}`);
  return new Response(JSON.stringify(obj), { status: code, headers: h });
}
const readCookie = (req: Request) => {
  for (const part of (req.headers.get("cookie") || "").split(";")) {
    const [k, ...v] = part.trim().split("=");
    if (k === "rumbo_sid") return v.join("=");
  }
  return "";
};

export default async (req: Request, ctx: Context) => {
  const url = new URL(req.url), path = url.pathname.replace(/\/+$/, "") || "/", method = req.method.toUpperCase();
  const secure = url.protocol === "https:";
  let body: Row = {};
  if (method !== "GET" && method !== "HEAD") {
    const raw = await req.text();
    if (raw.length > 2_000_000) return json(413, { error: "Solicitud demasiado grande." });
    if (raw) {
      if (!(req.headers.get("content-type") || "").includes("json")) return json(415, { error: "Se esperaba JSON." });
      try { body = JSON.parse(raw); if (!body || typeof body !== "object" || Array.isArray(body)) throw 0; }
      catch { return json(400, { error: "Datos no válidos." }); }
    }
  }
  for (const [m, rx, fn, auth] of routes) {
    const mt = path.match(rx);
    if (m !== method || !mt) continue;
    const client = await pool().connect();
    const tx = new Tx(client);
    try {
      await client.query("BEGIN");
      const cookie = readCookie(req);
      let user: Row | null = null;
      if (cookie) user = (await tx.one(
        "SELECT u.* FROM sessions s JOIN users u ON u.id=s.user_id WHERE s.token=? AND s.created > ?", cookie, now() - 30 * 86400)) || null;
      if (auth && !user) throw new ApiError(401, "Inicia sesión.");
      const res = await fn({ req, ctx, tx, user, body, m: mt, cookie });
      await client.query("COMMIT");
      if (res && typeof res === "object" && SESSION in res) return json(200, res.body, res[SESSION], secure);
      return json(200, res);
    } catch (e: any) {
      await client.query(e instanceof ApiError && e.keep ? "COMMIT" : "ROLLBACK").catch(() => {});
      if (e instanceof ApiError) return json(e.code, { error: e.message });
      console.error("Error interno:", e);
      return json(500, { error: "Error interno del servidor." });
    } finally {
      client.release();
    }
  }
  return json(404, { error: "No encontrado." });
};

export const config: Config = { path: "/api/*" };

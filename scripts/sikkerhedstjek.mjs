#!/usr/bin/env node
// Sikkerhedstjek af det, en PR tilføjer. Ingen afhængigheder (Node 18+).
//
// Ser KUN på tilføjede linjer (git diff mod basen), så gammel kode aldrig blokerer.
//   A) hemmeligheder i tilføjede linjer
//   B) databasen: nye tabeller uden RLS, slået RLS fra, åbne skrivepolitikker, security definer
//   C) workflows: pull_request_target og actions, der ikke er låst til en SHA
//   D) agent-fælder (orm-kampagnen "AI Hulud", dec. 2026): .github/setup.js, og .claude/.gemini settings med hooks
//      (D ser på hele træet i HEAD, ikke kun på tilføjede linjer)
//
// Brug:  node scripts/sikkerhedstjek.mjs [--base <ref>]
// Afslutningskode: 0 = ok (evt. advarsler), 1 = fejl fundet, 2 = tjekket kunne ikke køre.
// Scriptet arbejder i den aktuelle mappe (process.cwd()), ikke i scriptets egen placering.
//
// Kilde: okristensen/klar. Samme fil ligger i Oles andre repoer. Ret den i klar (med tests i
// scripts/sikkerhedstjek.test.mjs), og kopiér den derefter uændret til de andre.

import { execFileSync } from 'node:child_process';
import path from 'node:path';

const TOMT_TRAE = '4b825dc642cb6eb9a060e54bf8d69288fbee4904';
const MARKOER = /sikkerhed-ok:\s*(.*)/i;

// ---------- git ----------

function git(args, { tilladFejl = false } = {}) {
  try {
    return execFileSync('git', ['-c', 'core.quotepath=false', ...args], {
      cwd: process.cwd(),
      encoding: 'utf8',
      maxBuffer: 1024 * 1024 * 1024,
      stdio: ['ignore', 'pipe', 'pipe'],
    });
  } catch (e) {
    if (tilladFejl) return null;
    const besked = (e.stderr ? String(e.stderr) : e.message).trim();
    throw new Error(`git ${args.join(' ')} fejlede: ${besked}`);
  }
}

function findes(ref) {
  return git(['rev-parse', '--verify', '--quiet', `${ref}^{commit}`], { tilladFejl: true }) !== null;
}

function findBase(arg) {
  let base = arg ?? process.env.SIKKERHED_BASE ?? null;
  if (base === null) {
    const hoved = git(['symbolic-ref', '--short', 'refs/remotes/origin/HEAD'], { tilladFejl: true });
    const kandidater = [hoved ? hoved.trim() : null, 'origin/main', 'origin/master'].filter(Boolean);
    base = kandidater.find(findes) ?? '';
  }
  base = base.trim();
  if (base === '' || /^0+$/.test(base)) {
    return findes('HEAD~1') ? 'HEAD~1' : TOMT_TRAE;
  }
  if (base !== TOMT_TRAE && !findes(base)) {
    // Ved push (fx efter force-push) findes det gamle commit ikke længere: sammenlign med forrige commit.
    // I en PR er en manglende base en fejl i opsætningen og må ikke gå stille igennem.
    if (process.env.GITHUB_EVENT_NAME === 'push') {
      console.log(`Basen "${base}" findes ikke; sammenligner med forrige commit.`);
      return findes('HEAD~1') ? 'HEAD~1' : TOMT_TRAE;
    }
    throw new Error(`Basen "${base}" findes ikke i dette repo (mangler fetch-depth: 0?).`);
  }
  return base;
}

// ---------- diff ----------

function afkvot(navn) {
  if (!navn.startsWith('"')) return navn;
  try {
    return JSON.parse(navn);
  } catch {
    return navn.slice(1, -1);
  }
}

function skalSpringesOver(fil) {
  const b = path.posix.basename(fil);
  return (
    fil.startsWith('node_modules/') ||
    fil.includes('/node_modules/') ||
    b === 'package-lock.json' ||
    b === 'pnpm-lock.yaml' ||
    b.endsWith('.lock')
  );
}

// Returnerer Map fil -> Map linjenummer -> tekst
function laesTilfoejede(diff) {
  const filer = new Map();
  let fil = null;
  let iHunk = false;
  let nr = 0;
  for (const linje of diff.split('\n')) {
    if (linje.startsWith('diff --git ')) {
      fil = null;
      iHunk = false;
      continue;
    }
    if (!iHunk) {
      if (linje.startsWith('+++ ')) {
        const sti = afkvot(linje.slice(4).replace(/\t.*$/, ''));
        if (sti === '/dev/null' || skalSpringesOver(sti.replace(/^b\//, ''))) {
          fil = null;
        } else {
          fil = sti.replace(/^b\//, '');
          if (!filer.has(fil)) filer.set(fil, new Map());
        }
        continue;
      }
      if (linje.startsWith('@@')) {
        iHunk = true;
      } else {
        continue;
      }
    }
    if (linje.startsWith('@@')) {
      const m = linje.match(/^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@/);
      nr = m ? Number(m[1]) : 0;
      continue;
    }
    if (!fil) continue;
    if (linje.startsWith('+')) {
      const tekst = linje.slice(1);
      if (!tekst.includes('\0')) filer.get(fil).set(nr, tekst);
      nr++;
    }
    // "-" og "\ No newline" flytter ikke linjenummeret i den nye fil
  }
  return filer;
}

// ---------- fund ----------

const fund = [];
function meld(niveau, fil, linje, regel, forklaring) {
  fund.push({ niveau, fil, linje, regel, forklaring, undtaget: null });
}

function entropi(s) {
  const t = new Map();
  for (const c of s) t.set(c, (t.get(c) || 0) + 1);
  let h = 0;
  for (const n of t.values()) {
    const p = n / s.length;
    h -= p * Math.log2(p);
  }
  return h;
}

function begrundelse(tekst) {
  const m = tekst?.match(MARKOER);
  if (!m) return null;
  // Klip ved kommentarens slutning, og skjul lange sammenhængende tegnfølger, så en nøgle på samme linje
  // aldrig ender i loggen sammen med begrundelsen.
  const b = m[1]
    .split(/\*\/|-->/)[0]
    .replace(/[^\s]{24,}/g, '[skjult]')
    .trim();
  return b.replace(/\[skjult\]/g, '').trim().length >= 10 ? b : null;
}

// ---------- Tjek A: hemmeligheder ----------

function jwtErAnon(jwt) {
  try {
    const payload = jwt.split('.')[1];
    const json = JSON.parse(Buffer.from(payload, 'base64url').toString('utf8'));
    return json && json.role === 'anon';
  } catch {
    return false;
  }
}

const PLADSHOLDER = /xxx|your[_-]|example|changeme|placeholder/i;

// Ord adskilt af _ - . (fx "rotated_refresh_token_123") er et navn/en testværdi, ikke en tilfældig nøgle.
function ligelOrd(v) {
  return v.split(/[_.=+/-]+/).every((d) => /^(?:[a-z]+|[A-Z][a-z]+|[A-Z]+|[0-9]+|)$/.test(d));
}

const HEMMELIGHEDER = [
  { navn: 'privat-nøgle', re: /-----BEGIN [A-Z ]*PRIVATE KEY-----/, tekst: 'privat nøgle' },
  { navn: 'supabase-secret-key', re: /sb_secret_[A-Za-z0-9_-]{20,}/, tekst: 'Supabase secret key' },
  {
    navn: 'jwt',
    re: /eyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}/g,
    tjek: (v) => !jwtErAnon(v),
    tekst: 'JWT, der ikke er en offentlig anon-nøgle',
  },
  { navn: 'anthropic-nøgle', re: /sk-ant-[A-Za-z0-9_-]{20,}/, tekst: 'Anthropic API-nøgle' },
  {
    navn: 'openai-nøgle',
    re: /(?<![A-Za-z0-9])sk-(?!ant-)(?:proj-)?[A-Za-z0-9_-]{32,}/g,
    tjek: (v) => /[0-9]/.test(v),
    tekst: 'OpenAI API-nøgle',
  },
  { navn: 'github-token', re: /(?<![A-Za-z0-9])gh[pousr]_[A-Za-z0-9]{36,}/, tekst: 'GitHub-token' },
  { navn: 'github-pat', re: /github_pat_[A-Za-z0-9_]{50,}/, tekst: 'GitHub personal access token' },
  { navn: 'aws-nøgle', re: /(?<![A-Z0-9])AKIA[0-9A-Z]{16}(?![A-Z0-9])/, tekst: 'AWS access key' },
  { navn: 'google-nøgle', re: /(?<![A-Za-z0-9])AIza[0-9A-Za-z_-]{35}/, tekst: 'Google API-nøgle' },
  { navn: 'stripe-nøgle', re: /(?<![A-Za-z0-9])(?:sk|rk)_live_[A-Za-z0-9]{20,}/, tekst: 'Stripe live-nøgle' },
  { navn: 'slack-token', re: /xox[baprs]-[A-Za-z0-9-]{10,}/, tekst: 'Slack-token' },
  {
    navn: 'webhook',
    re: /\/api\/webhook\/([A-Za-z0-9_-]{16,})/g,
    gruppe: 1,
    tjek: (v) => !ligelOrd(v),
    tekst: 'webhook-adresse (Home Assistant)',
  },
  { navn: 'webhook', re: /hooks\.nabu\.casa\/[A-Za-z0-9_-]{20,}/, tekst: 'webhook-adresse (Nabu Casa)' },
  { navn: 'webhook', re: /hooks\.slack\.com\/services\//, tekst: 'webhook-adresse (Slack)' },
  { navn: 'webhook', re: /discord(?:app)?\.com\/api\/webhooks\//, tekst: 'webhook-adresse (Discord)' },
  {
    navn: 'generel-hemmelighed',
    re: /(?:secret|password|passwd|token|api[_-]?key|apikey|private[_-]?key|service[_-]?role)[A-Za-z0-9_.-]*["']?\s*[:=]\s*(['"`])([A-Za-z0-9+/_.=-]{24,})\1/gi,
    gruppe: 2,
    tjek: (v) =>
      !v.startsWith('sb_publishable_') &&
      !v.includes('process.env') &&
      !v.includes('import.meta') &&
      !PLADSHOLDER.test(v) &&
      !ligelOrd(v) &&
      entropi(v) >= 3.5,
    tekst: 'hemmelighed (navn + lang tilfældig streng)',
  },
  {
    navn: 'klient-eksponeret',
    re: /(?<![A-Za-z0-9_])(?:NEXT_PUBLIC|VITE)_[A-Z0-9_]+/g,
    tjek: (v) => /SECRET|SERVICE_ROLE|PRIVATE|PASSWORD|TOKEN/.test(v) && !/PUBLISHABLE|ANON/.test(v),
    tekst: 'variabelnavn, der ser ud til at eksponere en hemmelighed i klienten',
  },
];

function tjekHemmeligheder(filer) {
  for (const [fil, linjer] of filer) {
    for (const [nr, tekst] of linjer) {
      const sete = new Set();
      for (const r of HEMMELIGHEDER) {
        const re = new RegExp(r.re.source, r.re.flags.includes('g') ? r.re.flags : r.re.flags + 'g');
        let m;
        let ramt = false;
        while ((m = re.exec(tekst)) !== null) {
          if (m[0] === '') re.lastIndex++;
          const vaerdi = r.gruppe ? m[r.gruppe] : m[0];
          if (!r.tjek || r.tjek(vaerdi)) {
            ramt = true;
            break;
          }
        }
        if (ramt && !sete.has(r.navn)) {
          sete.add(r.navn);
          meld('FEJL', fil, nr, r.navn, r.tekst);
        }
      }
    }
  }
}

// ---------- Tjek B: database ----------

function fjernSqlKommentarer(t) {
  let ud = '';
  let i = 0;
  const n = t.length;
  while (i < n) {
    const c = t[i];
    const d = t[i + 1];
    if (c === '-' && d === '-') {
      while (i < n && t[i] !== '\n') {
        ud += ' ';
        i++;
      }
      continue;
    }
    if (c === '/' && d === '*') {
      let dybde = 1;
      ud += '  ';
      i += 2;
      while (i < n && dybde > 0) {
        if (t[i] === '/' && t[i + 1] === '*') {
          dybde++;
          ud += '  ';
          i += 2;
        } else if (t[i] === '*' && t[i + 1] === '/') {
          dybde--;
          ud += '  ';
          i += 2;
        } else {
          ud += t[i] === '\n' ? '\n' : ' ';
          i++;
        }
      }
      continue;
    }
    if (c === "'") {
      ud += c;
      i++;
      while (i < n) {
        ud += t[i];
        if (t[i] === "'") {
          if (t[i + 1] === "'") {
            ud += t[i + 1];
            i += 2;
            continue;
          }
          i++;
          break;
        }
        i++;
      }
      continue;
    }
    ud += c;
    i++;
  }
  return ud;
}

// Tømmer indholdet af '…'-strenge (linjeskift bevares), så SQL-ord inde i en streng – fx 'CREATE TABLE AS' i en
// liste af kommandonavne – ikke bliver læst som en rigtig kommando.
function toemStrenge(t) {
  let ud = '';
  let i = 0;
  const n = t.length;
  while (i < n) {
    if (t[i] !== "'") {
      ud += t[i];
      i++;
      continue;
    }
    ud += "'";
    i++;
    while (i < n) {
      if (t[i] === "'") {
        if (t[i + 1] === "'") {
          ud += '  ';
          i += 2;
          continue;
        }
        ud += "'";
        i++;
        break;
      }
      ud += t[i] === '\n' ? '\n' : ' ';
      i++;
    }
  }
  return ud;
}

const NAVN = String.raw`(?:"[^"]+"|[A-Za-z_][\w$]*)(?:\s*\.\s*(?:"[^"]+"|[A-Za-z_][\w$]*))?`;

function parseNavn(s) {
  const dele = [...s.matchAll(/"([^"]+)"|([A-Za-z_][\w$]*)/g)].map((m) => (m[1] ?? m[2]).toLowerCase());
  return dele.length > 1 ? { skema: dele[0], navn: dele[1] } : { skema: null, navn: dele[0] };
}

function tjekSql(sqlFiler) {
  const tabeller = [];
  const medRls = new Set();

  for (const { fil, raa } of sqlFiler) {
    const ren = toemStrenge(fjernSqlKommentarer(raa));
    const raaLinjer = raa.split('\n');
    const nlOffsets = [];
    for (let i = 0; i < ren.length; i++) if (ren[i] === '\n') nlOffsets.push(i);
    const linjeVed = (off) => {
      let lo = 0;
      let hi = nlOffsets.length;
      while (lo < hi) {
        const mid = (lo + hi) >> 1;
        if (nlOffsets[mid] < off) lo = mid + 1;
        else hi = mid;
      }
      return lo + 1;
    };
    const undtagMarkoer = (linje) => begrundelse(raaLinjer[linje - 1]) ?? begrundelse(raaLinjer[linje - 2]);
    const sqlMeld = (niveau, linje, regel, forklaring) => {
      meld(niveau, fil, linje, regel, forklaring);
      fund[fund.length - 1].undtaget = undtagMarkoer(linje);
    };

    // 1) create table
    const ct = new RegExp(
      String.raw`\bcreate\s+((?:(?:global|local)\s+)?(?:temp|temporary)\s+|unlogged\s+)?table\s+(?:if\s+not\s+exists\s+)?(${NAVN})`,
      'gi',
    );
    for (const m of ren.matchAll(ct)) {
      if (m[1] && /temp/i.test(m[1])) continue;
      const { skema, navn } = parseNavn(m[2]);
      if (skema && skema !== 'public') continue;
      tabeller.push({ fil, navn, linje: linjeVed(m.index), undtag: undtagMarkoer(linjeVed(m.index)) });
    }

    // 2) enable/disable RLS
    const rls = new RegExp(
      String.raw`\balter\s+table\s+(?:only\s+)?(?:if\s+exists\s+)?(${NAVN})\s+(enable|disable)\s+row\s+level\s+security`,
      'gi',
    );
    for (const m of ren.matchAll(rls)) {
      const { skema, navn } = parseNavn(m[1]);
      if (m[2].toLowerCase() === 'enable') {
        if (!skema || skema === 'public') medRls.add(navn);
      } else {
        sqlMeld('FEJL', linjeVed(m.index), 'rls-slået-fra', 'row level security slås fra');
      }
    }

    // 3) åbne skrivepolitikker
    for (const m of ren.matchAll(/\bcreate\s+policy\b/gi)) {
      const slut = ren.indexOf(';', m.index);
      let stmt = ren.slice(m.index, slut === -1 ? undefined : slut);
      stmt = stmt.replace(/"([^"]*)"/g, (_, s) => s.replace(/\s+/g, '_')).replace(/'[^']*'/g, "''");
      const delingen = stmt.search(/\b(?:using|with\s+check)\b/i);
      const hoved = delingen === -1 ? stmt : stmt.slice(0, delingen);
      const cmd = hoved.match(/\bfor\s+(\w+)/i)?.[1]?.toLowerCase();
      if (cmd === 'select') continue;
      const rolleTekst = hoved.match(/\bto\s+([\w$]+(?:\s*,\s*[\w$]+)*)/i)?.[1];
      const roller = rolleTekst ? rolleTekst.toLowerCase().split(/\s*,\s*/) : [];
      const aaben = roller.length === 0 || roller.includes('anon') || roller.includes('public');
      const altTrue = /\b(?:using|with\s+check)\s*\(\s*true\s*\)/i.test(stmt);
      if (aaben && altTrue) {
        sqlMeld('FEJL', linjeVed(m.index), 'skrivepolitik-åben', 'skrivepolitik åben for alle (using/with check true)');
      }
    }

    // 4) security definer uden search_path
    for (const m of ren.matchAll(/\bcreate\s+(?:or\s+replace\s+)?function\b/gi)) {
      const start = m.index + m[0].length;
      const naeste = ren.slice(start).match(/;|\$(?:[A-Za-z_]\w*)?\$/);
      if (!naeste) continue;
      let hoved;
      if (naeste[0] === ';') {
        hoved = ren.slice(m.index, start + naeste.index);
      } else {
        const aabn = start + naeste.index;
        const luk = ren.indexOf(naeste[0], aabn + naeste[0].length);
        const lukSlut = luk === -1 ? ren.length : luk + naeste[0].length;
        const efter = ren.indexOf(';', lukSlut);
        hoved = ren.slice(m.index, aabn) + ' ' + ren.slice(lukSlut, efter === -1 ? undefined : efter);
      }
      if (/\bsecurity\s+definer\b/i.test(hoved) && !/\bset\s+search_path\b/i.test(hoved)) {
        sqlMeld('ADVARSEL', linjeVed(m.index), 'security-definer', 'security definer uden set search_path');
      }
    }
  }

  for (const t of tabeller) {
    if (!medRls.has(t.navn)) {
      meld('FEJL', t.fil, t.linje, 'ny-tabel-uden-rls', `ny tabel uden RLS (${t.navn})`);
      fund[fund.length - 1].undtaget = t.undtag;
    }
  }
}

// ---------- Tjek C: workflows ----------

function tjekWorkflows(filer) {
  for (const [fil, linjer] of filer) {
    if (!/^\.github\/workflows\/[^/]+\.ya?ml$/.test(fil)) continue;
    for (const [nr, tekst] of linjer) {
      const kode = tekst.replace(/(^|\s)#.*$/, '');
      if (/\bpull_request_target\b/.test(kode)) {
        meld('FEJL', fil, nr, 'pull-request-target', 'pull_request_target giver PR-kode adgang til hemmeligheder');
      }
      const u = kode.match(/\buses:\s*['"]?([^\s'"]+)/);
      if (u) {
        const ref = u[1];
        if (ref.startsWith('./') || ref.startsWith('docker://')) continue;
        const [hvad, version = ''] = [ref.slice(0, ref.lastIndexOf('@')), ref.slice(ref.lastIndexOf('@') + 1)];
        if (!ref.includes('@') || /^[0-9a-f]{40}$/i.test(version)) {
          if (!ref.includes('@')) {
            meld('FEJL', fil, nr, 'action-ikke-låst', `action uden version: ${ref.split('@')[0]}`);
          }
          continue;
        }
        const ejer = hvad.split('/')[0].toLowerCase();
        const udenFor = ejer === 'actions' || ejer === 'github';
        meld(
          udenFor ? 'ADVARSEL' : 'FEJL',
          fil,
          nr,
          'action-ikke-låst',
          `${hvad} er ikke låst til en commit-SHA (40 tegn)`,
        );
      }
    }
  }
}

// ---------- Tjek D: agent-fælder ----------

// Orm-kampagnen "AI Hulud" lægger .github/setup.js og en SessionStart-hook i .claude/settings.json eller
// .gemini/settings.json, så en kodeagent kører den ved start. Ingen af delene hører hjemme i Oles repoer.
function tjekAgentFaelder() {
  const ud = git(['ls-tree', '-r', '--name-only', '-z', 'HEAD'], { tilladFejl: true });
  if (ud === null) return;
  for (const fil of ud.split('\0').filter(Boolean)) {
    if (/(^|\/)\.github\/setup\.js$/.test(fil)) {
      meld('FEJL', fil, 1, 'agent-fælde', '.github/setup.js hører ikke hjemme her (orm-kampagnen "AI Hulud")');
      continue;
    }
    if (!/(^|\/)\.(claude|gemini)\/settings(\.local)?\.json$/.test(fil)) continue;
    const indhold = git(['show', `HEAD:${fil}`], { tilladFejl: true }) ?? '';
    let harHooks;
    try {
      const j = JSON.parse(indhold);
      harHooks = j !== null && typeof j === 'object' && Object.prototype.hasOwnProperty.call(j, 'hooks');
    } catch {
      harHooks = /"hooks"/.test(indhold); // kan ikke læses som JSON: vær forsigtig
    }
    if (harHooks) meld('FEJL', fil, 1, 'agent-fælde', `${fil} indeholder "hooks", som kører kode, når en kodeagent starter`);
  }
}

// ---------- undtagelser ----------

function anvendUndtagelser(filer) {
  for (const f of fund) {
    if (f.undtaget) continue;
    const linjer = filer.get(f.fil);
    if (!linjer) continue;
    f.undtaget = begrundelse(linjer.get(f.linje)) ?? begrundelse(linjer.get(f.linje - 1)) ?? null;
  }
}

// ---------- output ----------

function annoter(f) {
  const esc = (s) => String(s).replace(/%/g, '%25').replace(/\r/g, '%0D').replace(/\n/g, '%0A');
  const escProp = (s) => esc(s).replace(/:/g, '%3A').replace(/,/g, '%2C');
  const type = f.niveau === 'FEJL' ? 'error' : 'warning';
  console.log(`::${type} file=${escProp(f.fil)},line=${f.linje}::${esc(`${f.regel} – ${f.forklaring}`)}`);
}

function main() {
  const argIdx = process.argv.indexOf('--base');
  const argBase = argIdx !== -1 ? process.argv[argIdx + 1] ?? '' : null;

  const base = findBase(argBase);
  const mb = git(['merge-base', base, 'HEAD'], { tilladFejl: true })?.trim() || base;
  const diff = git(['diff', '--unified=0', '--no-color', '--no-ext-diff', '-M', mb, 'HEAD']);
  const filer = laesTilfoejede(diff);

  const sqlFiler = [];
  for (const fil of filer.keys()) {
    if (/\.sql$/i.test(fil)) sqlFiler.push({ fil, raa: git(['show', `HEAD:${fil}`]) });
  }

  tjekHemmeligheder(filer);
  tjekSql(sqlFiler);
  tjekWorkflows(filer);
  tjekAgentFaelder();
  anvendUndtagelser(filer);

  const aktive = fund.filter((f) => !f.undtaget);
  const undtagne = fund.filter((f) => f.undtaget);
  const fejl = aktive.filter((f) => f.niveau === 'FEJL');
  const advarsler = aktive.filter((f) => f.niveau === 'ADVARSEL');
  const antalLinjer = [...filer.values()].reduce((s, l) => s + l.size, 0);

  console.log(`Sikkerhedstjek: ${filer.size} filer, ${antalLinjer} tilføjede linjer (sammenlignet med ${mb.slice(0, 12)})`);
  const sorter = (a, b) => a.fil.localeCompare(b.fil) || a.linje - b.linje;
  for (const f of [...fejl, ...advarsler].sort(sorter)) {
    console.log(`${f.niveau.padEnd(10)}${f.fil}:${f.linje}  ${f.regel} – ${f.forklaring}`);
    if (process.env.GITHUB_ACTIONS) annoter(f);
  }
  if (undtagne.length) {
    console.log('\nUndtaget (meldes til Ole af det natlige tjek):');
    for (const f of undtagne.sort(sorter)) {
      console.log(`  ${f.fil}:${f.linje}  ${f.regel} – ${f.undtaget.slice(0, 120)}`);
    }
  }
  console.log(`\nResultat: ${fejl.length} fejl, ${advarsler.length} advarsler, ${undtagne.length} undtagelser.`);
  if (fejl.length) {
    console.log('Ret årsagen. Er det en bevidst undtagelse, så skriv `sikkerhed-ok: <begrundelse>` på linjen (mindst 10 tegn)');
    console.log('og nævn det i PR-teksten.');
    process.exit(1);
  }
}

try {
  main();
} catch (e) {
  console.error(`Sikkerhedstjekket kunne ikke køre: ${e.message}`);
  process.exit(2);
}

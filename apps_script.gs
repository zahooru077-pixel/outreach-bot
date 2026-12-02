// Tracker webhook for the outreach bot (Outreach tab of the tracker sheet).
//  action 'pull': returns up to `limit` rows whose Status is exactly "Not sent" (verified leads added by the lead finder).
//  a send with `row`: updates that existing row in place (so a sheet lead never gets a second row).
//  a send without `row`: appends a new row (leads the bot found itself, bounces, alerts).
// Colors: Sent -> light blue (+ matching NPI Directory row), bounce/fail/error/blocked -> red, do not contact/not interested -> yellow.
const SECRET = 'CHANGE_ME';
const BLUE = '#bdd9fa', RED = '#f5b5b5', YELLOW = '#ffeb3b';
const VNAME = {A: 'A - PHP/IOP programs', B: 'B - Psychiatry groups', C: 'C - PMHNP/small practices'};
function norm(s) { return String(s || '').toLowerCase().replace(/\b(llc|pllc|pc|pa|inc|psc|ltd|corp|co)\b/g, '').replace(/[^a-z0-9]/g, ''); }
function out_(s) { return ContentService.createTextOutput(s); }
const FREE = /^(gmail|yahoo|hotmail|outlook|aol|icloud|msn|live|comcast|att|sbcglobal|protonmail|me|ymail|bellsouth|verizon)\./;
function pull_(out, limit) {
  const last = out.getLastRow(); if (last < 2) return {leads: [], done_domains: []};
  const v = out.getRange(2, 1, last - 1, 22).getValues(); const res = []; const done = {};
  for (let i = 0; i < v.length; i++) {
    const st = String(v[i][8]).trim();
    if (st && st !== 'Not sent') {
      [v[i][4], v[i][18]].forEach(function (x) { const m = String(x || '').toLowerCase().match(/@([\w.-]+)/); if (m && !FREE.test(m[1])) done[m[1]] = 1; });
    }
  }
  for (let i = 0; i < v.length && res.length < limit; i++) {
    const r = v[i];
    if (String(r[8]).trim() !== 'Not sent' || String(r[21] || '').trim()) continue;
    const em = String(r[18] || r[4] || '').trim(); if (!/@/.test(em)) continue;
    res.push({row: i + 2, practice: r[0], provider: r[1], state: r[2], type: r[3], email: em, site: r[5], version: String(r[6] || '').trim().charAt(0),
              subject: r[7], notes: r[14], contact: r[15], title: r[16], greet: r[19]});
  }
  return {leads: res, done_domains: Object.keys(done)};
}
function doPost(e) {
  const d = JSON.parse(e.postData.contents);
  if (d.secret !== SECRET) return out_('no');
  if (d.action === 'pull') {
    const ss = SpreadsheetApp.getActiveSpreadsheet();
    return out_(JSON.stringify(pull_(ss.getSheetByName('Outreach'), Math.min(Number(d.limit) || 100, 500))));
  }
  const lock = LockService.getScriptLock(); lock.waitLock(30000);
  try {
    const ss = SpreadsheetApp.getActiveSpreadsheet();
    const out = ss.getSheetByName('Outreach');
    const st = String(d.status || 'Sent');
    let r;
    if (d.row) {
      r = Number(d.row);
      const em = String(out.getRange(r, 19).getValue() || out.getRange(r, 5).getValue()).trim().toLowerCase();
      if (em !== String(d.email).trim().toLowerCase()) return out_('rowmismatch');
      out.getRange(r, 8, 1, 3).setValues([[d.subject, st, d.date]]);
      out.getRange(r, 14, 1, 2).setValues([[d.followup, 'Sent by bot']]);
      if (d.greet) out.getRange(r, 20).setValue(d.greet);
    } else {
      const row = [d.practice, '', d.state, d.type || '', d.email, d.site || '', d.version || '', d.subject, st, d.date,
                   'No', '', '', d.followup, 'Sent by bot', d.contact || '', d.title || '', '', d.email, d.greet || 'Hi there',
                   VNAME[d.version] || d.version || ''];
      out.appendRow(row); r = out.getLastRow();
    }
    const low = st.toLowerCase();
    const color = /bounce|fail|error|blocked/.test(low) ? RED : (/do not contact|not interested/.test(low) ? YELLOW : BLUE);
    out.getRange(r, 1, 1, 21).setBackground(color);
    if (color === BLUE) {
      const npi = ss.getSheetByName('NPI Directory');
      let hit = null;
      if (d.npi) hit = npi.getRange('J:J').createTextFinder(String(d.npi)).matchEntireCell(true).findNext();
      if (!hit && d.practice) {
        const names = npi.getRange(2, 1, npi.getLastRow() - 1, 1).getValues(); const key = norm(d.practice);
        for (let i = 0; i < names.length; i++) if (norm(names[i][0]) === key) { hit = npi.getRange(i + 2, 1); break; }
      }
      if (hit) npi.getRange(hit.getRow(), 1, 1, 12).setBackground(BLUE);
    }
    return out_('ok');
  } finally { lock.releaseLock(); }
}

// Tracker webhook for the outreach bot. Writes each send into the Outreach tab exactly like the manual drip,
// and applies the tracker's color rules:
//   Sent -> light blue row (Outreach A:U) + matching NPI Directory row light blue
//   Bounced / failed / blocked -> red row
//   Do not contact / Not interested -> yellow row
const SECRET = 'CHANGE_ME';
const BLUE = '#bdd9fa', RED = '#f5b5b5', YELLOW = '#ffeb3b';
const VNAME = {A: 'A - PHP/IOP programs', B: 'B - Psychiatry groups', C: 'C - PMHNP/small practices'};
function norm(s) { return String(s || '').toLowerCase().replace(/\b(llc|pllc|pc|pa|inc|psc|ltd|corp|co)\b/g, '').replace(/[^a-z0-9]/g, ''); }
function doPost(e) {
  const d = JSON.parse(e.postData.contents);
  if (d.secret !== SECRET) return ContentService.createTextOutput('no');
  const lock = LockService.getScriptLock(); lock.waitLock(30000);
  try {
    const ss = SpreadsheetApp.getActiveSpreadsheet();
    const out = ss.getSheetByName('Outreach');
    const st = String(d.status || 'Sent');
    const row = [d.practice, '', d.state, d.type || '', d.email, d.site || '', d.version || '', d.subject, st, d.date,
                 'No', '', '', d.followup, 'Sent by bot', d.contact || '', d.title || '', '', d.email, d.greet || 'Hi there',
                 VNAME[d.version] || d.version || ''];
    out.appendRow(row);
    const r = out.getLastRow();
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
    return ContentService.createTextOutput('ok');
  } finally { lock.releaseLock(); }
}

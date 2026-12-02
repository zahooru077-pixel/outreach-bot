// Paste into the tracker sheet: Extensions > Apps Script. Set SECRET, then Deploy > New deployment > Web app,
// Execute as: Me, Who has access: Anyone. Copy the web app URL for the bot.
const SECRET = 'CHANGE_ME';
function doPost(e) {
  const d = JSON.parse(e.postData.contents);
  if (d.secret !== SECRET) return ContentService.createTextOutput('no');
  const ss = SpreadsheetApp.getActiveSpreadsheet();
  const sh = ss.getSheetByName('Bot Sends') || ss.insertSheet('Bot Sends');
  if (sh.getLastRow() === 0) sh.appendRow(['Date','Practice','Email','State','Subject','Status','Follow-up','Source']);
  sh.appendRow([d.date, d.practice, d.email, d.state, d.subject, d.status, d.followup, d.source]);
  return ContentService.createTextOutput('ok');
}

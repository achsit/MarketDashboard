/**
 * Paste this into a private Apps Script web app. Do not put the token in MarketDashboard.
 * Script properties: GITHUB_TOKEN with permission to dispatch workflows on achsit/MarketDashboard.
 * The public workflow validates the body and commits only the allowlisted digest.
 *
 * Gemini posts:
 * {
 *   "session_date_et": "YYYY-MM-DD",
 *   "generated_at_hkt": "YYYY-MM-DD HH:mm",
 *   "quiet": false,
 *   "stories": [
 *     { "headline": "", "why_it_matters": "", "source": "", "source_url": "https://..." }
 *   ]
 * }
 */
function allowlisted(raw) {
  var stories = [];
  var list = raw && raw.stories ? raw.stories : [];
  for (var i = 0; i < list.length; i++) {
    var story = list[i] || {};
    stories.push({
      headline: story.headline,
      why_it_matters: story.why_it_matters,
      source: story.source,
      source_url: story.source_url
    });
  }
  return {
    session_date_et: raw.session_date_et,
    generated_at_hkt: raw.generated_at_hkt,
    quiet: raw.quiet,
    stories: stories
  };
}

function doPost(e) {
  var token = PropertiesService.getScriptProperties().getProperty('GITHUB_TOKEN');
  var payload = allowlisted(JSON.parse(e.postData.contents));
  var response = UrlFetchApp.fetch('https://api.github.com/repos/achsit/MarketDashboard/dispatches', {
    method: 'post',
    contentType: 'application/json',
    headers: {
      Authorization: 'Bearer ' + token,
      Accept: 'application/vnd.github+json',
      'X-GitHub-Api-Version': '2022-11-28'
    },
    payload: JSON.stringify({ event_type: 'news', client_payload: payload }),
    muteHttpExceptions: true
  });
  return ContentService.createTextOutput(String(response.getResponseCode()));
}

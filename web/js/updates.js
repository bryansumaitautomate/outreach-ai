/* What's new: the updates page and its "New" badge in the sidebar.
   To announce something, add an entry at the TOP of UPDATES, in plain words a
   member would use. `items` are [kind, text, optional link]; kind is new|better|fixed. */
const UPDATES = [
  { id: "2026-12-26g", date: "26 December 2026", title: "Pick your AI model in the chat box", items: [
    ["new", "Click the model name in Nova's message box to search and switch AI models, or to pick another saved provider key. Nova uses it for chats and drafting.", "#/assistant"],
    ["better", "The + button's File option now shows documents and text files, not images. Use Image for pictures.", "#/assistant"],
  ] },
  { id: "2026-12-26f", date: "26 December 2026", title: "See replies and stop follow-ups automatically", items: [
    ["new", "Turn on replies for a Resend domain. Outreach reads the answers, stops that person's follow-ups in the campaign and shows them on the new Replies page.", "#/domain"],
    ["new", "Get a copy of each reply in your own inbox. Answer it there and it goes straight to the person.", "#/replies"],
    ["better", "Outreach now checks for replies before it sends follow-ups. If it can't check, follow-ups wait."],
  ] },
  { id: "2026-12-26e", date: "26 December 2026", title: "Add images and files from one button", items: [
    ["new", "The + button in Nova's message box lets you choose an image or a file.", "#/assistant"],
    ["better", "The moving background now also shows in the chat window when you start a new chat. Turn it off in Settings, under Appearance.", "#/settings"],
  ] },
  { id: "2026-12-26d", date: "26 December 2026", title: "See how full a chat is and jump between your messages", items: [
    ["new", "A small ring in Nova's message box shows how full the current chat is. Click it to see the chat's space and your model's all-time requests and tokens.", "#/assistant"],
    ["new", "On the Nova page, the lines at the left of the chat mark the messages you sent. Hover or click them to open a list and jump to any message. On phones, tap Messages in the header.", "#/assistant"],
  ] },
  { id: "2026-12-26c", date: "26 December 2026", title: "Terms and Privacy Policy", items: [
    ["new", "Terms and Conditions and a Privacy Policy are now available from the sign-in page and the sidebar."],
  ] },
  { id: "2026-12-26b", date: "26 December 2026", title: "A simpler Home page", items: [
    ["new", "Home is simpler. What needs you comes first, followed by clear results and your campaigns. New accounts get a short setup checklist instead of zeros and an empty chart."],
    ["better", "The sent count now includes emails that got a reply or bounced, so it no longer drops when someone replies."],
    ["fixed", "The Reject and Delete buttons on Review now line up with the email above them."],
  ] },
  { id: "2026-12-26a", date: "26 December 2026", title: "Type with your voice in Nova", items: [
    ["new", "Tap the mic in Nova and talk. Your words appear in the message box as you speak. Choose English or Filipino; nothing is sent until you press Send.", "#/assistant"],
  ] },
  { id: "2026-12-25d", date: "25 December 2026", title: "Add people straight to a campaign", items: [
    ["new", "Add people straight to a campaign page: type or paste email addresses, upload a CSV file, or pick from Contacts. No list needed.", "#/campaigns"],
    ["new", "When you upload a CSV file, match each column to a ready-made field or your own custom variable, such as pain_point. Use it in an email as {{pain_point}}."],
    ["new", "Repeated email addresses in a CSV file are combined, and people already in the campaign or another campaign are skipped unless you choose otherwise. You see what will change before adding anyone."],
    ["new", "Insert variables from a menu beside each step’s subject and body, preview a step for a person in the campaign, and add a backup word for blanks like {{first_name|there}}."],
  ] },
  { id: "2026-12-25c", date: "25 December 2026", title: "Nova reads more kinds of files", items: [
    ["new", "Attach JSON, PowerPoint, older Excel files, web pages, saved emails, RTF and other text files, plus GIF and more photo types. If Nova can't read a file, it says why and what to send instead.", "#/assistant"],
  ] },
  { id: "2026-12-25b", date: "25 December 2026", title: "A moving background", items: [
    ["new", "Home, the login page and a new Nova chat have a slow-moving background. Turn it off any time in Settings, under Appearance.", "#/settings"],
  ] },
  { id: "2026-12-25", date: "25 December 2026", title: "Attach files and images to Nova", items: [
    ["new", "Attach PDFs, Word, Excel, CSV, text files and images to a Nova message with the paperclip button, by pasting a screenshot, or by dropping files on the chat. Files aren't saved; Nova can read them and suggest your ideal customer with a button to search Find prospects pre-filled.", "#/assistant"],
    ["new", "Nova never changes anything in a message with attachments — ask for a change in your next message."],
  ] },
  { id: "2026-12-24", date: "24 December 2026", title: "Shorter chats and better company search", items: [
    ["new", "This page. A “New” badge appears in the sidebar when something changes."],
    ["new", "Add, edit and delete companies, and add contacts to them. Click a company to open it.", "#/companies"],
    ["new", "Set a company's location on a map: search, paste an address or map link, or move the pin.", "#/companies"],
    ["new", "Detect address finds a company's address from its website or the map.", "#/companies"],
    ["new", "See when each contact, company and campaign was added, and a History of every draft, approval, send, reply and edit since.", "#/contacts"],
    ["new", "Select everyone from one company, or every draft in one campaign, with a single click.", "#/review"],
    ["new", "Approving an email also approves its follow-ups. Review shows them together, and they send automatically when due unless the person replies, bounces or unsubscribes.", "#/review"],
    ["new", "Switch between past chats, or search them, from the small Nova window."],
    ["better", "Nova handles a whole request in one message: it creates the campaign, writes the steps, adds people by email address and drafts. If something is missing, it asks you.", "#/assistant"],
    ["new", "Remove someone from a campaign without deleting the contact, and add them back later.", "#/campaigns"],
    ["better", "Campaigns show how many follow-ups are still to come and when, so “sent” no longer looks like finished.", "#/campaigns"],
    ["better", "Scrollbars match the light and dark themes."],
    ["better", "Nova shows how many drafts are ready with a link to Review, instead of pasting every email into the chat.", "#/review"],
    ["better", "Find contacts now reads a company's contact page and can show its shared inbox, such as info@.", "#/companies"],
    ["better", "Find prospects matches the type of business as well as its name. It uses free map servers that are sometimes busy, so a search may need another try.", "#/prospect"],
    ["better", "Quiet hours are shown as 8:00 PM – 8:00 AM instead of 20:00–08:00.", "#/campaigns"],
    ["fixed", "Pages no longer get stuck loading when you click between them quickly."],
    ["fixed", "When a list can't load, the page says so and offers Try again, instead of looking empty."],
    ["fixed", "Dates and times are shown in your own time zone everywhere."],
    ["fixed", "“Select all” no longer stays ticked when only some drafts are selected."],
    ["fixed", "Saving a contact who has an email but no name no longer fails."],
  ] },
  { id: "2026-12-23", date: "23 December 2026", title: "Clearer sending and a safer Nova", items: [
    ["new", "Nova asks you to press a button before it deletes, sends or activates anything that would send email.", "#/assistant"],
    ["new", "Choose your AI provider from a list of cards and add your key.", "#/settings"],
    ["new", "Reject, restore or delete drafts, one at a time or many at once.", "#/review"],
    ["better", "Campaigns say why an email failed, or what an approved email is waiting for.", "#/campaigns"],
    ["better", "If we can't confirm that an email went out, we ask you before sending it again."],
    ["better", "Campaigns are marked Completed when every email has been sent."],
    ["fixed", "The Nova page no longer scrolls past the end of the chat."],
  ] },
];

const UPDATE_KINDS = { new: "New", better: "Improved", fixed: "Fixed" };
function updatesKey() { return "outreach.ui.updatesSeen::" + ((ME && ME.email) || "__anon"); }

// Runs on every page change, so the badge is right after a login or a visit.
function paintUpdatesBadge() {
  const badge = document.getElementById("nvUpdatesNew");
  if (!badge) return;
  let seen = "";
  try { seen = localStorage.getItem(updatesKey()) || ""; } catch (e) { /* ignore */ }
  badge.hidden = !ME || seen >= UPDATES[0].id;
}

NV.updates = async (el) => {
  try { localStorage.setItem(updatesKey(), UPDATES[0].id); } catch (e) { /* ignore */ }
  paintUpdatesBadge();
  el.innerHTML = wrap(wHead("What's new", "The latest changes to the app, newest first.") +
    UPDATES.map((u) => `<section class="w-update">
      <time datetime="${esc(u.id.slice(0, 10))}">${esc(u.date)}</time>
      <h2>${esc(u.title)}</h2>
      <ul>${u.items.map(([kind, text, href]) => `<li>
        <span class="w-update-kind is-${kind}">${UPDATE_KINDS[kind]}</span>
        <span>${esc(text)}${href ? ` <a href="${esc(href)}" aria-label="Open: ${esc(text)}">Open</a>` : ""}</span></li>`).join("")}</ul>
    </section>`).join(""));
};

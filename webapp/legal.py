"""Legal documents embedded as source — served at /privacy and /terms.

OPERATOR: these are a draft describing what this code does, not legal advice.
Before running a public instance, set LEGAL_CONTACT, LEGAL_LOCATION and
LEGAL_BACKUPS in .env (they replace the "[Operator: ...]" placeholders; see
.env.example) and review the text for your situation.
"""
import html
import os

PRIVACY_POLICY = """# Privacy Policy

**Last Updated:** December 3, 2026

This Privacy Policy describes how this Discord bot ("Bot") and its web admin
panel ("Web Panel") collect, use, and protect information. The Bot is an
instance of Feedsassa, which is based on Tausendsassa; it is run by the
operator named in Section 10, not by the authors of that software.

## 1. Information We Collect

### Automatically Collected Data
- **Discord Server IDs and names**: To keep each server's configuration.
- **Discord Channel IDs**: To post feeds in the channels admins choose.
- **Discord User IDs**: For Web Panel login, feedback senders who are not
  anonymous, and the admin who made a change (see "Activity Log" below).
- **Interaction Data**: Slash commands, button clicks and other component
  interactions, needed to respond to them. They are not stored.

### Data Provided by Server Admins
- **Feed Settings**: Feed URLs, target channels, category filters, colours,
  names and avatars.
- **Server Settings**: The channel for feed alerts, if an admin sets one.

### Feedback
- **Feedback Submissions**: Message, subject and anonymity choice sent with
  `/feedback` or a feed card's Feedback button. Anonymous feedback is stored
  without your user ID.
- **Feedback Conversations**: When an admin replies to non-anonymous feedback,
  the reply is sent to you as a direct message, and both that reply and your
  direct-message answers to the Bot (text and the first image, up to 5 MB) are
  stored as the conversation thread. Direct messages are only stored if you
  have submitted feedback before.

### Activity Log
- The Web Panel's Log lists, per server, feed problems the Bot encountered
  (failed fetches or posts, feeds turned off) and changes admins made to feeds and
  feedback, with the admin's Discord user ID and display name.

### OAuth2 Data (Web Panel)
- When you log in, the Web Panel receives your Discord user ID, username,
  avatar and the list of servers you belong to. It keeps your ID, username,
  avatar and the servers you can manage in your session cookie (Section 6); it
  does not store them in its database.

### Technical Data
- **Log Files**: Error and operational logs of the Bot and Web Panel. They
  can include Discord user and server IDs (for example of admins who log in
  to the Web Panel or change a setting, or of members who send named feedback
  or reply to it by DM), never the ID of an anonymous feedback sender.
- **Cache Data**: HTTP caching for feed requests (ETag, Last-Modified) and
  cached webhook details, managed automatically.

## 2. How We Use Information

- **Feeds**: Fetch the configured RSS/Atom, Reddit and Bluesky feeds and post
  new entries to the configured channels, mostly through Discord webhooks.
- **Feedback**: Deliver feedback to the server's admins and the Bot operator,
  and let admins reply by direct message.
- **Web Panel**: Let server admins manage their servers' feeds and feedback,
  and show them their server's Activity Log.
- **Operation**: Keep the Bot running, monitor its health and fix problems.

No information is sold, traded or rented. External services are contacted only
as each feature requires (Section 4).

## 3. Data Storage and Security

### Storage
- **Database**: PostgreSQL on the operator's server.
- **Logs**: Rotating log files.
- **Backups**: [Operator: describe your backups, or state that there are none.]

### Security
- Database and server access is limited to the Bot operator.
- Database credentials are never exposed to Discord or Web Panel visitors.
- The Web Panel only shows a server to users with administrator permission on
  it (and to the Bot owner), and only that server's data.

### Retention
- **Server Configuration and Feedback**: Kept while the Bot is on the server,
  or until admins or the operator delete them.
- **Activity Log**: Entries are deleted after 30 days.
- **Posted-Entry Records** (to avoid posting duplicates): Pruned automatically.
- **Log Files**: The Bot's log files are deleted after 30 days. The Bot's
  and Web Panel's console logs are limited to 30 MB per service, oldest lines
  first out, and start over whenever the service is updated.
- **Cache**: Cleaned up automatically.
- **Backups**: Deleted data can stay in backups until those expire (see
  "Backups" above).

## 4. Third-Party Services

- **Discord**: All Bot functionality runs through Discord's API, which receives
  user, server and message data as part of normal operation.
- **Feed Sources**: The configured feed URLs are fetched, and article pages may
  be fetched to find images and videos.
- **Reddit and Bluesky**: Reddit feeds use Reddit's public RSS (and, if the
  operator configures a Reddit cookie, its JSON API for image galleries);
  Bluesky feeds use the Bluesky public API.
- **Media Hosts**: Images and videos linked from feed entries are displayed
  through Discord.

## 5. Your Choices

- **Anonymous Feedback**: `/feedback` has an anonymous option.
- **Deletion Requests**: Ask a server administrator or the Bot operator
  (Section 10) to delete your feedback or conversation.
- **Server Admins** can view and manage their server's feeds and feedback in the
  Web Panel, and remove the Bot from their server at any time.

## 6. Cookies

The Web Panel uses one cookie, `session`. It holds your Discord user ID,
username, avatar and the servers you can manage, signed so it cannot be
altered (but not encrypted), and expires after 7 days. No tracking or
advertising cookies are used.

## 7. Legal Basis

- **Legitimate Interest**: Operating the Bot and the Web Panel.
- **Consent**: Submitting feedback and answering by direct message.
- **Contract Performance**: Providing the services server admins set up.

## 8. Location and Transfers

- The Bot and Web Panel run on a server in [Operator: country/region].
- Discord processes data globally under its own policies.
- Feeds are fetched from servers worldwide, depending on the configured URLs.

## 9. Children's Privacy

The Bot is not intended for children under 13 and does not knowingly collect
their information. If you believe a child has provided information, contact
the operator.

## 10. Changes and Contact

This policy may change; updates are posted at `/privacy` with a new date.

For privacy questions or requests:
- [Operator: contact, e.g. Discord username or email]
- Use `/feedback` in any server where the Bot is active
"""

TERMS_OF_SERVICE = """# Terms of Service

**Last Updated:** December 7, 2026

These Terms of Service ("Terms") govern your use of this Discord bot ("Bot")
and its web admin panel ("Web Panel"). The Bot is an instance of Feedsassa,
based on Tausendsassa, run by the operator named in Section 9. By using the
Bot, you agree to these Terms. If you do not agree, do not use the Bot.

## 1. Services Provided

1. **News Feeds**: Posts new entries from RSS/Atom, Reddit and Bluesky feeds to
   channels chosen by server admins, with optional category filters.
2. **Feedback**: Lets members send feedback to server admins and the operator,
   and lets admins reply by direct message.
3. **Web Panel**: A browser dashboard where server admins manage feeds and
   feedback and see their server's Activity Log.

## 2. User Responsibilities

1. **Server Management**: Admins are responsible for adding and configuring the
   Bot in their servers.
2. **Permissions**: Give the Bot the permissions it needs: view channels, send
   messages, embed links, attach files and manage webhooks.
3. **Content Compliance**: Do not use the Bot to distribute illegal content or
   spam, or to violate Discord's Terms of Service or Community Guidelines.
4. **Feed Sources**: Admins are responsible for the feeds they configure. The
   Bot does not endorse or moderate third-party content.
5. **Web Panel Access**: Access is limited to Discord users with administrator
   permission on servers where the Bot is active. Do not try to access servers
   you do not administer.

## 3. Third-Party Content

The Bot republishes content from sources configured by server admins. The
operator is not responsible for its content, accuracy or availability; admins
should make sure their use complies with each source's terms.

## 4. Data

Data collection and use is described in the [Privacy Policy](/privacy).

## 5. Service Availability

1. The Bot is provided "as is", with no guarantee of uptime or availability.
2. Features may change, pause or end, for example because of maintenance or
   Discord API changes.
3. The operator may stop serving any server, for instance for violations of
   these Terms.

## 6. Prohibited Uses

1. Violating Discord's Terms of Service or Community Guidelines.
2. Attempting to exploit, attack, abuse or gain unauthorized access to the Bot,
   the Web Panel or their APIs.
3. Illegal activity, harassment, or distributing prohibited content, including
   through configured feeds or feedback.

## 7. Limitation of Liability

1. The Bot is provided without warranty of any kind, express or implied.
2. The operator and the software's authors are not liable for damages arising
   from use of, or inability to use, the Bot or Web Panel.
3. Users and admins assume the risks of relying on third-party content and
   services.

## 8. Changes and Termination

These Terms may change; updates are posted at `/terms` with a new date, and
continued use means acceptance. Admins may remove the Bot at any time. When the
Bot leaves a server, that server's data is no longer used but may remain in
backups.

## 9. Contact

- [Operator: contact, e.g. Discord username or email]
- Use `/feedback` in any server where the Bot is active
"""


# The operator's details come from .env, so they stay out of the code (and out
# of other people's installs of it). An unset or blank value keeps the
# placeholder on the page.
PLACEHOLDERS = {
    "LEGAL_CONTACT": "[Operator: contact, e.g. Discord username or email]",
    "LEGAL_LOCATION": "[Operator: country/region]",
    "LEGAL_BACKUPS": "[Operator: describe your backups, or state that there are none.]",
}


def _fill(text: str) -> str:
    for key, placeholder in PLACEHOLDERS.items():
        value = os.environ.get(key, "").strip()
        if value:
            # Markdown links in the value still work; HTML shows as text.
            text = text.replace(placeholder, html.escape(value))
    return text


def privacy_policy() -> str:
    return _fill(PRIVACY_POLICY)


def terms_of_service() -> str:
    return _fill(TERMS_OF_SERVICE)

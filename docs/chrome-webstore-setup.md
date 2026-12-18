# Chrome Web Store setup (one time)

Chrome has no equivalent of AMO's unlisted signing: [Linux is the only platform
where Chrome installs an extension hosted outside the Web
Store](https://developer.chrome.com/docs/extensions/how-to/distribute/host-on-linux).
On macOS an **unlisted** Web Store item is the only way to get a signed,
auto-updating extension. Unlisted still means [reviewed, like a public
item](https://developer.chrome.com/docs/webstore/cws-dashboard-distribution);
it just isn't in search.

Google's API can upload and publish new versions, but it [cannot create an
item or fill in its listing](https://developer.chrome.com/docs/webstore/using-api).
So the first version goes up by hand. `prepare_chrome.sh` makes everything
that takes.

## 1. Prepare

```bash
./prepare_chrome.sh
```

It builds the extension and writes `dist/chrome-store/`:

- the zip to upload;
- the store icon (`icon-128.png`, the extension's own);
- two 1280×800 screenshots: the real popup, rendered by headless Chrome, beside
  a label dt_label drew from sample data;
- the small (440×280) and marquee (1400×560) promo tiles;
- `listing.md`, with every field's text, the privacy answers, and a
  justification for each permission. It fails if the manifest asks for a
  permission that has none.

## 2. Upload by hand

In the [Developer Dashboard](https://chrome.google.com/webstore/devconsole/):

1. First time only: register (a one-off fee) and turn on **2-Step
   Verification** for the Google account. Publishing is blocked without it,
   and the error doesn't say so clearly. Then, on the dashboard's
   **Settings** page, enter the publisher's **contact email** and verify it
   (Google emails a link): nothing publishes until that's done either.
2. **Add new item** and upload the zip.
3. Fill in **Store listing**, **Privacy** and **Distribution** from
   `listing.md`, with the images from the same folder. Visibility:
   **Unlisted**.
4. **Submit for review.** This first publish by hand matters: the API [refuses
   to publish after a visibility change until you have published once with
   that visibility](https://developer.chrome.com/docs/webstore/using-api).

## 3. API access for publish_chrome.sh

```bash
./prepare_chrome.sh --credentials
```

prints what to set up in [Google Cloud](https://console.cloud.google.com),
signed in as the account that owns the item:

1. A project with the **Chrome Web Store API** enabled.
2. **Google Auth Platform**: Branding (app name, your email); Audience:
   External, with yourself as a test user, then **Publish app**. While it is in
   Testing, sign-ins expire after 7 days and publishing fails with an unclear
   auth error.
3. **Clients > Create client**, type **Desktop app**. Download its JSON.

Then:

```bash
./prepare_chrome.sh --credentials ~/Downloads/client_secret_….json
```

It opens Google's sign-in in your browser and receives the answer on a
loopback port (no OAuth Playground, no redirect URI to register). Then it asks
for the publisher ID (dashboard: Publisher > Settings) and the item ID (paste
the item's dashboard address), saves `~/.discogstool/cws_auth` (mode 600), and
checks the API can read the item.

## Routine releases

```bash
# bump "version" in BOTH ext/chrome/manifest.json and ext/firefox/manifest.json
./publish_chrome.sh          # build, upload, submit for review
./publish_chrome.sh --status # check review state
./publish_chrome.sh --upload # upload without submitting
```

A test keeps the two manifests' versions equal.

**Gotchas**

- Re-using a version number is rejected. Bump it first.
- Review takes from minutes to several days; a version isn't installable until
  it passes.
- Localhost host permissions sometimes draw reviewer questions. The
  justification in `listing.md` (a helper program on the same computer,
  nothing sent anywhere else) is the honest answer.
- A refresh token is revoked after six months unused. Run
  `./prepare_chrome.sh --credentials FILE` again.

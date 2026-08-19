# AI setup prompt

Paste this into Claude Code, Cursor, or any coding agent, from a clone of this
repo, to get a guided install:

---

You are setting up TokenPulse, a self-hosted AI usage and cost panel, from the
repo you are in. Read README.md fully first; it is accurate and current.

My environment: [Raspberry Pi 5 with the official touch display | headless
Linux box]. My providers: [Anthropic / OpenAI / OpenRouter / Claude Code].

Do this with me, verifying each step before moving on:

1. Run `sudo ./deploy/install.sh` and confirm both systemd units it reports.
2. Walk me through creating each provider credential I listed, using the
   "Provider setup" section of README.md. Be explicit about which need ADMIN
   keys and org-owner access, and warn me before I create an OpenAI admin key
   about what it can do.
3. Put the keys in /etc/tokenpulse/secrets.env, never echo them, and set
   INGEST_TOKEN and API_TOKEN to fresh random values.
4. Run `tokenpulse check` and interpret the output with me until every
   configured provider reports ok.
5. If I use Claude Code, set up the workstation forwarder on my desktop
   machine per the README, including the scheduled task on Windows.
6. If I use Home Assistant, wire up whichever of the two integration paths I
   prefer.
7. Show me the panel and the /admin.html console, and confirm writes from a
   non-panel browser require the API token.

Rules: never print a secret value; verify with commands rather than assuming;
if a provider fails, read the daemon journal and the provider file in
tokenpulse/providers/ before guessing.

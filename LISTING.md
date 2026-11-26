# AnkiWeb listing copy — Agent Connect

**Title:** Agent Connect 🔧 — let AI build, fix, and tune your Anki

**Tags:** ankiconnect api ai agent claude chatgpt automation fsrs

**Support page / homepage:** https://github.com/mattccorrell-svg/agent-connect

**Versions:** min 25.09, max 26.09

Images: `branding/` (sources) → hosted from github.com/mattccorrell-svg/anki-addons/screenshots

---

## Description (paste into AnkiWeb)

![Agent Connect: give your AI real hands inside Anki](https://raw.githubusercontent.com/mattccorrell-svg/anki-addons/main/screenshots/agent-connect-hero.png)

AI assistants are good at Anki work: turning lecture slides into cards, cleaning up a messy deck, working out why reviews keep piling up. What they've lacked is a safe way to reach in and actually do it. Agent Connect is that bridge.

It's a fork of AnkiConnect, so anything that already talks to AnkiConnect works with it. On top of that it adds 70 actions built for an AI or a script that changes a lot at once, where a mistake would be costly.

**What your AI can do with it**

1. **Build cards in bulk.** Add, edit, or retag hundreds of notes in one step, including native image occlusion cards. Crop an occluded image and the masks move with it.
2. **Give your collection a checkup.** One call looks for broken clozes, missing or unused media, duplicates, leeches, risky deck settings, and overdue backlogs. Every problem comes with the action that fixes it.
3. **Make repairs the careful way.** Anki's own Check Database (after a fresh backup) and Check Media, plus a media trash you can restore from.
4. **Tune your reviews.** Run Anki's FSRS optimizer, or ask "what if my retention were 0.85?" and see the daily workload before anything changes. Deck options and note type changes are previewed first.
5. **Test the add-ons it writes.** Install an add-on into a throwaway, offline copy of Anki (several at once, so you can build more than one add-on at a time), screenshot what it draws, and read its errors. Your real profile is never touched. Mac only for now.
6. **Stay cheap to run.** A short catalog of every action costs about 2.5k tokens instead of 28k, so your AI spends its budget on your cards, not the manual.

![Preview, apply, undo: nothing changes until you see it](https://raw.githubusercontent.com/mattccorrell-svg/anki-addons/main/screenshots/agent-connect-safety.png)

**Built so you can trust it**

- **Preview first.** Every bulk action has a dry run that lists exactly what would change and writes nothing.
- **One undo.** A whole batch lands as a single, named entry in Edit → Undo.
- **Honest answers.** Results say what changed, what was already fine, and what was skipped. A batch that "succeeded" while skipping 40 notes says so.
- **Scheduling stays put.** Field edits are checked after every write to make sure review history wasn't touched. Sync is verified against AnkiWeb, and deck exports refuse to quietly leave out cards stuck in filtered decks.
- **A paper trail.** An audit log records each change an agent makes.

**Getting started**

Install, restart Anki, and point your AI or script at `http://localhost:8766`. It speaks the AnkiConnect format, so a good first request is:

    {"action": "plusInfo", "version": 6, "params": {"detail": "brief"}}

That returns a one-line summary of every action, plus where the two helper scripts that come in the download live: `ac.py`, a compact command line, and `anki_sandbox.py`, which runs the throwaway test copies of Anki. Agent Connect works on its own. If you also keep stock AnkiConnect (say, for Yomitan), the two sit side by side on ports 8765 and 8766.

**Security**

Like AnkiConnect, it listens only on your own computer and has no password by default, so any program on your machine can reach it. Never expose the port to the internet or a shared network. Set `apiKey` in the config to lock it down. The add-on testing switch (`devTools`) is off by default; leave it off on the profile you study with.

**Good to know**

- Requires Anki 25.09 or newer (tested on 26.9.4). Built and tested on macOS; Windows and Linux reports are welcome on GitHub.
- The four AnkiHub actions are experimental and depend on the AnkiHub add-on. Optional-tag suggestions are staged for you to submit yourself; nothing is posted for you.
- One deliberate difference from stock Anki: rescheduling a suspended card keeps it suspended, and says so. Turn this off with `preserveSuspendedOnReschedule: false`.

**Credit and license**

A fork of [AnkiConnect](https://ankiweb.net/shared/info/2055492159) by Alex Yatskov (FooSoft Productions), whose work makes this possible. Not affiliated with or endorsed by him. GPLv3, like the original. Full source, specification, and 33 test suites: [github.com/mattccorrell-svg/agent-connect](https://github.com/mattccorrell-svg/agent-connect)

Made by Matthew Correll, a medical student who also made [Year in Cards](https://ankiweb.net/shared/info/1715143676), [Swole Mate](https://ankiweb.net/shared/info/1875761360), [Manna](https://ankiweb.net/shared/info/1138259160), [Study Lounge](https://ankiweb.net/shared/info/469771230), and [UBridge](https://ankiweb.net/shared/info/6988853).

Enjoying it? You can [support more of my work](https://ko-fi.com/mccorrell) ☕

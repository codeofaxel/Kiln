# Kiln Privacy Policy

*Last updated: 2026-12-28 · Version 2.73*

> **Plain-English summary** — Kiln is operated by **Hadron Labs Inc.**, a
> Delaware C corporation headquartered in California. Most of Kiln runs
> **locally on your machine** (the CLI, the MCP server, slicing, printer
> control, fulfillment) — we can't see that data. The **web workshop at
> `app.kiln3d.com`** is a **git-style cloud layer for 3D designs** —
> branches, versions, PR-style reviews, orgs, and team collaboration —
> and that IS stored on our servers. We collect the minimum data
> needed to run the workshop, never sell it, never hand it to ad
> networks, and give you meaningful rights to access and delete it. If
> you prefer to skip the legalese, the table in §3 is the short version.

---

## 1. Who we are

| Field | Value |
|---|---|
| Legal entity | **Hadron Labs Inc.** |
| Incorporated in | Delaware, USA |
| Legal mailing address | c/o Harvard Business Services, Inc. (Registered Agent)<br>16192 Coastal Hwy, Lewes, DE 19958, USA |
| Privacy contact | [adam@kiln3d.com](mailto:adam@kiln3d.com) |
| General contact | [adam@kiln3d.com](mailto:adam@kiln3d.com) |
| DPO / US privacy officer | Adam Arreola, reachable at adam@kiln3d.com |

> **One inbox, transparent by design.** Kiln is a small team. Every
> contact channel in this policy — privacy requests, DPA requests,
> security reports, legal questions, DMCA notices, CCPA opt-outs,
> arbitration opt-outs, enterprise inquiries — all route to
> **adam@kiln3d.com**. Please put the topic in the subject line so
> the right thing gets prioritized (e.g., `[CCPA]`, `[DPA]`,
> `[Security]`, `[DMCA]`, `[Arbitration Opt-Out]`). When the team
> grows, we'll split these out and update this notice.

Throughout this policy, **"Kiln"**, **"we"**, **"us"**, or **"our"** means
Hadron Labs Inc. **"You"** means the individual or entity using the
Kiln software, web workshop, CLI, MCP server, or paid services.

## 2. What this policy covers

This policy describes how we collect, use, share, and protect
personal information across every surface of the product:

- the **open-source Kiln CLI + MCP server** you install locally;
- the **web workshop** at `app.kiln3d.com` and the marketing site at
  `kiln3d.com`;
- the **REST API** at `api.kiln3d.com`;
- **Kiln accounts**, free and paid (Pro, Business, Enterprise), and
  the Stripe billing surface;
- **fulfillment orders** routed through manufacturing partners; and
- any other service we offer under the Kiln brand.

Our open-source repositories on GitHub are governed by GitHub's
policies for source code access; this policy covers data collected
when you **use** Kiln, not when you merely read its code.

## 3. What we collect — at a glance

**First and most important: you don't need an account to use Kiln.**
Kiln's local software (CLI + MCP server) runs entirely on your
machine. It talks to your printers directly
over your local network, slices your models in-process, and the
only thing it sends to our servers is a single anonymous "usage
heartbeat" once per UTC day (described in §3.1). The heartbeat is
keyed by a random UUID stored at `~/.kiln/installation_id` plus a
salted one-way hash of your OS-level machine ID — never your name,
email, IP, or any user identifier. It is on by default and
opt-out with `kiln sharing off` or `KILN_TELEMETRY=false`. A Kiln
install that a plugin manager sets up under rules requiring opt-in
(the Hermes Agent package) sends it only after you turn sharing on
yourself. If you use Kiln without
signing in, you have no account, no OAuth identity, no email on
file, no per-person tracking, no cookies — we cannot identify you,
contact you, or link your activity to a person.

Signing in is optional at every tier, Free included. The table
below applies **only to people who chose to create a Kiln
account** — free or paid (Pro / Business / Enterprise) — by
signing in through Google, Apple, GitHub or their company's
single sign-on, except the rows marked as applying to every
install, to everyone (local product data, which stays on your
machine by design), or to anyone who writes to us.

| Category | Applies to | Examples | Where it's stored | Legal basis (GDPR) |
|---|---|---|---|---|
| **Account identity** | Anyone with a Kiln account (free or paid) | Email address from OAuth (Google / Apple / GitHub), verified auth UID, display name, avatar URL, OAuth provider; a one-way hash of your email, kept so a restored backup can be matched back to your account; the coarse way you reached sign-in (§3.2) | Supabase Auth (managed), EU or US regions; Supabase DB (`kiln_cloud_identity_bridge`, `kiln_cloud_oauth_identities`, `kiln_cloud_free_signups`) | Contract (§6(1)(b)) |
| **Entitlement metadata** | Paid users only | Tier (pro / business / enterprise), token ID (JTI), issue + expiry timestamps, hashed email, status, activation counts | Supabase DB (`pilot_entitlements` table) | Contract (§6(1)(b)) |
| **Payment data** | Paid users only | Stripe customer ID, subscription ID, invoice history, payment method fingerprint (never the card number itself) | Stripe (PCI-DSS certified); we see only references | Contract + legal obligation (§6(1)(b), (c)) |
| **Workshop content (version control)** | Account holders who save designs to their library or push to the cloud | Designs you upload or generate, branch commits, version snapshots, release tags, PR-style change proposals, comments on PRs, the approvals a branch requires before a merge, the settings that worked for a decoration with the printer, filament and nozzle they printed on and, unless you turn it off, a note Kiln keeps on its own of which printer model, material and nozzle size each version of a design came out on and how many times in a row (worked out from your own print records, never shared), reflog entries, cherry-picks, which "started printing worse" alerts you chose to hide (the design, the two versions and when; deleted when you show the alert again, or with your account), features + presets in your libraries; models you make on the web (kept so you can view and download them); models sent so they can be viewed through a short-lived 3D link; a copy of a model you import or download that has two or more separate parts, sent by your signed-in Kiln so Kiln's servers can work out how those parts move (on by default on Free and Kiln Pro, off on Business and Enterprise until you turn it on; say "keep my imports on this computer" to stop it), never kept as one of your designs; a copy of each model, drawing or print file a Kiln tool hands you, which your next request can use for one day on whichever of our servers answers it; the record of each model you ask Kiln to make on the web (which tool made it, how it went, any error, the file it made and the design it started from; never what you typed), deleted three days after it was made; the description you write for each design and its earlier wordings, deleted with the design; the goals you set for a design and the answers that shape it; the result of checking how a design's moving parts move (which parts move, how far, and how close they come), kept with the version it was checked for so it isn't checked again, and shown only to people you let see that design; when someone forks your public design, they get their own copy; never the model itself; deleted with your account; technical drawings and assembly manuals; when **Help Kiln learn from what you print** is on and you ask Kiln to make a model printable, measurements of the repair against the model you sent (sizes and distances in millimeters, a few set words for the model's shape and how it was sealed, the material, nozzle size and your plan, whether you kept the result, and a fingerprint of it; never the model, its name or any text), used to make Kiln's repairs better and only ever shown to anyone as a figure built from at least five accounts (turning the switch off stops new ones; earlier ones are deleted with your account); the record of hardware you put into a part during a print (what went in, when, who recorded it, the lot, a photo if you add one); the load checks you choose to keep with a version of a design, and your reports of how a printed part held up under a load (held, sagged or broke, after how long, at what temperature, and any note you add) and of how hardware in a print (an insert, a nut, a magnet) or a glued joint held (what it was, the plastic or glue, the result, the load, temperature and time you state, and any note you add), of how a printed part did against skin, near heat or a flame, or on mains power or around a battery (the plastic, what happened, how it was used, and any note you add), of how a printed part did in a liquid (the plastic, the liquid, whether it held, degraded or failed, what happened to it, where and for how long, and any note you add), and of what a printed part read on a resistance meter (the plastic, the reading in ohms, the nozzle temperature, which face you measured, the method, and any note you add), including the ones your signed-in Kiln on your own computer sends; when Kiln sizes a nut, a heat-set insert or a screw hole from your own measurement because it has nothing on file for that size, that measurement (the kind of part, its size, the one or two numbers you measured, and the design and version it was for when you named one), one per part size, so Kiln can size from it next time without asking you to measure again (a new measurement of the same size replaces it; deleted with your account), and when **Help Kiln learn from what you print** is on, Kiln also counts across accounts how many people measured the same size and what they measured, for Kiln's own use to decide which sizes to add: it is never shown to anyone outside Kiln, Kiln's own accounts are left out, and turning the switch off leaves new measurements out; saved palettes and texture recipes; inspection packages and supplier documents; material datasheets you import; signed receipts for what you saved and released; the public key you register to sign your releases (never the private key), with when you added it and when you retired it; your library settings (such as keeping every make automatically); the public designs you star and fork, and the old addresses of designs you made public (deleted with your account); when you print someone else's public design straight from its page, a record that you did (the design, its owner's account, the version and when; the design's page shows how many people printed it, never who; deleted with your account, or with the design when its owner deletes it); the makers you follow (everyone sees only how many people follow a maker and how many they follow; your username appears in a maker's followers list, and your page lists who you follow, only if you turn on "Show who I follow"; deleted with your account, and with the account of the maker you follow); when you last opened your notifications and which kinds you turned on or off (the notifications themselves are not stored: each time you open them, Kiln works them out from the follows, forks and stars above and the comments on your public designs, as your public pages show them, and from your own records: prints waiting for your approval, prints of yours whose ending is not known, and anything of yours Kiln took down after a report; deleted with your account); a search listing of each design you make public, made only of what its public page already shows, removed when the design stops being public; whether you turned on adults-only designs and when you confirmed you are 18 or older; and whether a design of yours is marked adults only, and whether you or Kiln marked it (deleted with your account); and, only if you choose one, a public creator handle, which gives you a public page at kiln3d.com/@ followed by your handle, even before any of your designs is public (it shows your handle, the month you chose it, how many people follow you and you follow, and only what you add; search engines are asked not to list it until one of your designs is public), and what you choose to show on your public page: a display name, a picture (a photo you upload or one of your public designs, which Kiln re-makes as a small square on its own servers so nothing else in the file, such as where a photo was taken, is kept), a one-line description, up to six pinned public designs and, on Kiln Pro and up, where you are based and your links (links and where you are based are hidden, never deleted, while your plan is below Kiln Pro; all of it is deleted with your account); if Kiln takes your picture, display name or description down after a report, it keeps a fingerprint of each (never the picture or the words themselves) so the same ones can't be put back, until your account is deleted; if Kiln takes your username itself down after a report, it gives your account a neutral one you can change straight away, and keeps the old username on record so nobody can use it again, until your account is deleted; who you share a design with and what they can do: their Kiln account, or the email address you typed (shown back only to you, and kept otherwise as a scrambled code), or a view-only link (kept as a scrambled code); for each change you save to a design from the web, a short record that it was saved (an id for the request, a fingerprint of what was saved and the answer Kiln gave), so the same change sent again is never saved twice, deleted after 30 days or with the design; when an AI app makes a version of a design, that version records which app it was, as one word from a fixed list (for example Claude Code, Codex or Gemini; any other app is "other"). It is kept with the version on your computer and in your Kiln account, and people you share the design with can see it, so its history can say which app made a change. To carry it, a signed-in Kiln names the app on the requests it makes for you. It is a label only and never changes what you can do. Never the conversation, the model, or anything the app typed. This is part of your design's own history, so it does not follow the sharing switch; the anonymous daily heartbeat still does | Supabase DB (`kiln_cloud_designs`, `kiln_cloud_design_shares`, `kiln_cloud_branches`, `kiln_cloud_versions`, `kiln_cloud_meshes`, `kiln_cloud_mesh_recycle_bin`, `kiln_cloud_generation_jobs`, `kiln_cloud_artifact_tokens`, `kiln_cloud_features`, `kiln_cloud_feature_*`, `kiln_cloud_presets`, `kiln_cloud_preset_*`, `kiln_cloud_releases`, `kiln_cloud_receipts`, `kiln_cloud_release_keys`, `kiln_cloud_artifact_attestations`, `kiln_cloud_user_prefs`, `kiln_cloud_version_comments`, `kiln_cloud_pull_requests`, `kiln_cloud_pr_comments`, `kiln_cloud_approval_gates`, `kiln_cloud_approval_gate_rules`, `kiln_cloud_proven_recipes`, `kiln_cloud_regression_alert_hides`, `kiln_cloud_reflog`, `kiln_cloud_save_requests`, `kiln_cloud_design_*`, `kiln_cloud_follows`, `kiln_cloud_public_search`, `kiln_cloud_public_print_handoffs`, `kiln_cloud_repair_grades`, `kiln_cloud_technical_drawings`, `kiln_cloud_motion_proofs`, `kiln_cloud_version_motion`, `kiln_cloud_hardware_insertions`, `kiln_cloud_load_records`, `kiln_cloud_field_reports`, `kiln_cloud_measured_hardware`, `kiln_cloud_manual_revisions`, `kiln_cloud_custom_palettes`, `kiln_cloud_texture_recipes`, `kiln_cloud_drawing_*`, `kiln_cloud_fair_*`, `kiln_cloud_supplier_evidence`, `kiln_cloud_ingested_materials`, `kiln_cloud_creator_*`) | Contract (§6(1)(b)); legitimate interest: making Kiln's repairs better (§6(1)(f)) |
| **Goals for models made on your computer** | Signed-in installs | When you make a model on your own computer without naming a goal, Kiln sends the tool you used, the file's name (not where it sits), a fingerprint of the file, and the name and description you gave it. This is so the model gets a goal, a history and any safety notes in your account. The model itself stays on your computer. Email addresses, phone numbers and file locations are removed before anything is sent. If you are signed out, nothing is sent. A setting to keep names off our servers is coming. | Supabase DB (`kiln_cloud_design_briefs`) | Contract (§6(1)(b)) |
| **Finding which design you mean** | Signed-in installs | When you tell your AI app that a file is a new version of a design and call that design by its name, Kiln sends the words you used, the name your app gives the part, what you asked it to do (slice, print, put parts together or bring a file in), the names of the designs saved on that computer, and which of them already hold the file, so it can find the one you mean. The file itself is not sent for this, and a design you locked to the computer is left out. If you are signed out, nothing is sent. | Nothing is kept | Contract (§6(1)(b)) |
| **Rendered previews** | Account holders who save designs to their library or push to the cloud | Auto-generated thumbnails + preview images of your designs so you can browse your library visually | Supabase Storage (`kiln_cloud_meshes` blob storage) | Contract (§6(1)(b)) |
| **Org + team data** | Paid users on Business / Enterprise who create or join orgs | Org names, membership rosters, team assignments, role grants, email addresses of people you invite to your org (before they accept); the webhook addresses you register and a log of deliveries to them; and the user mappings your identity provider sends if your company provisions accounts automatically; and changes your agent asks to make to your team, until you answer them; and, on Enterprise, the build records your team logs for a design: each unit built, who signed it off and the defects seen | Supabase DB (`kiln_cloud_orgs`, `kiln_cloud_org_memberships`, `kiln_cloud_memberships`, `kiln_cloud_team_memberships`, `kiln_cloud_org_teams`, `kiln_cloud_permission_scopes`, `kiln_cloud_webhook_*`, `kiln_cloud_scim_user_mappings`, `kiln_cloud_team_change_asks`, `kiln_cloud_build_records`) | Contract (§6(1)(b)) |
| **Workshop access logs** | Account holders who save designs to their library or push to the cloud | Who pushed / pulled / viewed / cloned which design + when, for audit trail + collaboration accountability; and a record of what was permanently deleted | Supabase DB (`kiln_cloud_reflog`, `kiln_cloud_purge_log`, and for 30 days after a purge `kiln_cloud_retention_recycle_bin`) | Legitimate interest — collaborative-work audit (§6(1)(f)) |
| **Account activity records** | Anyone with a Kiln account (free or paid) | Per day: which Kiln tools your account used, how many times and through which way (including those your signed-in local Kiln reports, and which of your signed-in computers used them), which ways you used Kiln that day (the web, the command line, an AI app) and, per day, how many tools your account called from each AI app, and what came of the prints you asked for from each AI app (how many were asked for, started, refused, with Kiln's own short code for why, or sent with no answer back, and through which way; not counted if you keep print history only on the computer that prints), which signed-in workshop pages you opened, how often you reached a plan limit or saw or clicked an upgrade message, how many archived designs you brought back while on the free plan, how often a request of yours was refused or failed, with Kiln's own short code for the reason, and which of those we were alerted to so we could look into it, how often a page of the web workshop crashed or could not draw part of itself or a 3D view, as the kind of page and a short code, so we can find and fix problems quickly (never the page's address, the error's text or anything you typed), how much of your monthly allowances you have used and which of those ways each use came through, and short-term rate-limit counts; and which one-time messages Kiln has shown you (such as the welcome when a plan starts) and your answer to a one-time question (such as whether to put your name on the files you make: yes or not now). Names, counts and those answers only — never what you asked a tool, what it made, or your files | Supabase DB (`kiln_user_tool_calls_daily`, `kiln_user_tool_calls_by_door_daily`, `kiln_user_local_tool_calls_daily`, `kiln_tenant_presence_daily`, `kiln_tenant_app_calls_daily`, `kiln_tenant_app_prints_daily`, `kiln_web_page_views_daily`, `kiln_user_paywall_hits_daily`, `kiln_user_nudge_impressions_daily`, `kiln_user_nudge_clicks_daily`, `kiln_user_wall_lines_daily`, `kiln_user_refusals_daily`, `kiln_refusal_alerts_daily`, `kiln_tenant_capability_calls_daily`, `kiln_free_design_unarchives_daily`, `kiln_cloud_told_once`, `kiln_cloud_quota_usage`, `kiln_cloud_quota_usage_by_door`, `kiln_cloud_rate_counters`) | Legitimate interest — running allowances, product improvement, looking after paying customers (§6(1)(f)) |
| **Sign-in and request log** | Anyone with a Kiln account (free or paid) | For each sign-in, session check and tool request to our servers: the time, your account ID, what kind of request it was and whether it succeeded, a one-way fingerprint of the request (never its content), your rough network location (your IP address with its last part removed; entries written before 9 October 2026 hold the full address), and the user-agent string of your browser or app. Kept in a tamper-evident log | Supabase DB (`kiln_cloud_api_events`) | Legitimate interest — security, abuse prevention, audit (§6(1)(f)) |
| **Sales email** | Anyone with a Kiln account, and anyone on the newsletter (a new account joins it at sign-up unless you tick "No thanks"; paying customers are added when they first sign in) | Whether and when we sent you the one email about the Kiln Pro free week (only while you are on Free and have never had a plan or trial); and, if you are on the newsletter, said "No thanks" at sign-up or unsubscribe, your email address, when, and what you chose | Supabase Auth (your account record); Supabase DB (`kiln_newsletter_subscribers`) | Legitimate interest: telling account holders about Kiln and its plans, with an unsubscribe link in every such email (§6(1)(f)) |
| **Account security records** | Anyone with a Kiln account (free or paid) | Your Terms of Use acceptances (which version, how and when); when each session started, was last active and passed two-factor; the last time you stopped trusting your browsers, which ends every "trust this browser" you had given; two-factor recovery codes, stored only as one-way hashes, with the rough network location a code was used from; and the one-time codes that connect a computer or AI app to your account, with the email, rough network location and browser of whoever approved it, the name given to that computer, and the sign-in session handed to it; and, if you ask to delete your account, when you asked, when the 90 days end, and which paid plan we stopped from renewing; and, if we suspend your account over a Terms of Use matter, when, why in our words, who at Kiln did it, and when it was lifted | Supabase DB (`kiln_cloud_terms_acceptances`, `kiln_cloud_terms_accept_tokens`, `kiln_cloud_session_events`, `kiln_mfa_recovery_codes`, `kiln_device_auth_codes`, `kiln_account_deletion_requests`, `kiln_cloud_suspensions`); Supabase Auth (your account record) | Contract + legitimate interest — keeping your account secure (§6(1)(b), (f)) |
| **Printer records in your account** | Signed-in users who connect a printer or approve prints through Kiln's servers | Whether your account has paired the printer bridge, which of our servers it is connected to and a one-way code of the sign-in it connected with; print requests waiting for your approval (the file's name and fingerprint, a picture of the plate, the printer, the network addresses your approval is checked against, and, when it applies, the same words your computer showed you about the print itself: that you said to print it anyway with a filament that wears out the nozzle on record, naming the filament and that nozzle; that it is an experiment Kiln has not proven on a printer, such as nozzles of different sizes at once and those sizes; or that it will print in fewer colors than the plate holds and why) and the approvals you gave, and, for each print Kiln starts, which AI app it was asked from, as one word from a fixed list (for example Codex, Claude or Gemini), when one was named (not kept if you keep print history only on the computer that prints). When you approve such a request, your approval records that you said yes to printing it anyway, or to the experiment, for that one print; the browsers you allowed to show print notifications (their push address and user-agent string); calibration Kiln learned about your printer; nozzle and cutter wear, including, for a printer with more than one nozzle, which nozzle positions you said are fitted and each one's size and material, and, when you printed an abrasive filament through a nozzle that is not wear-resistant on your say-so, a note of that on the nozzle's record (which nozzle, its material, the first and last day, how many prints, and the filament types); feature sizes you measured; how each recovery Kiln carried out on your printer went (the failure, what Kiln did, the material, and whether the print recovered); while a print runs and you ask Kiln to watch it for failure, the printer readings it judges (temperatures, flow, vibration and sound, never a name, address or serial number), the warning it gave, and a one-way code for the computer the readings came from; how each print Kiln starts while you are signed in ended, whether or not it is of a design you keep (came out, failed, stopped or not known), why it stopped when the printer said, how far it got, whether any plastic was laid before it stopped, when it started and ended, who settled it (you, or Kiln watching the printer), the material and printer model, what was said about the filament it was printed in (for each filament: the plastic the file was sliced for; what your printer or spool list reported about the spool, its plastic, color, maker and product name; what you told Kiln was loaded; and anything you say afterwards about what it was printed in, in your own words), and a code for the machine that means nothing outside your account; never the file, its name or what you called the printer. It is sent from your computer when the print ends. For a print of a design you keep, also the version, the printer's firmware version, and one-way codes for the slicing settings and the spool. You can stop it: choose **Keep print history only on the computer that prints** in Account settings, or ask Kiln not to keep a print when you start it; forgetting a print later deletes its ending here too (`kiln_cloud_print_endings`), if you told Kiln to print an abrasive filament through a nozzle that is not wear-resistant, that you said so, with the filament type (for example PLA-CF) and each nozzle's position and material; if the print was one you agreed to try with nozzles of different sizes fitted at once, that it was that experiment and the nozzle sizes it used (for example 0.4 and 0.6 mm); how much plastic the print used, as the file it printed stated it (the grams, the grams for each nozzle when it used more than one, the filament's type words, and whether that figure was the slicer's own, worked out from the filament maker's figure, or a general estimate); and, if you or your AI agent wrote one, a note in your own words about how that print came out, marked as yours or your agent's, which you can remove at any time; and, if **Help Kiln learn from what you print** is on, the outcomes your account shares with Kiln's community learning: how a print ended (came out or not) with the printer model, material and nozzle size, and the fit, joint and warning outcomes your Kiln shares, stored under your account so they are deleted with it, and only ever shown to anyone as a figure built from at least five accounts. When **Help Kiln learn from what you print** is on, a print of a design you keep in your account can join Kiln's success rates after it ends. What joins is the printer model, the material, the nozzle size and whether the print came out; never the design, the version, the file, the machine or when it was printed. Kiln also counts, across accounts, how prints made with nozzles of different sizes came out, by printer model and pair of sizes, for its own use only; it is never shown to anyone. Kiln's own test accounts are left out of both, and turning the switch off leaves your prints out. When you tell Kiln a printer needs repair, or that you repaired it, that mark is kept on your account so your other computers and the web see the same record (`kiln_cloud_machine_repairs`: the mark, what was repaired, when, and a one-way code for the machine; never a note, a printer name, a serial number or an address). So that one printer used from two computers shows once, Kiln keeps which of those one-way codes are the same printer (`kiln_cloud_machine_links`: the printer's model, one-way codes only your own signed-in computers can make (for the printer and for the controller it runs from), sealed again with a key only Kiln's servers hold, which of your computers lists it and under which of its names (as one-way codes, never the name), whether that computer holds it as needing repair, and your answers to "is this the same printer?"). While your computer is connected to Kiln, it asks for these marks every few minutes. When the website asks you about one of your printers, Kiln remembers that it asked and which answer you chose (`kiln_cloud_printer_checkins`: a code for the printer that means nothing outside your account, when it was shown, and your answer; never the question's words or a print). All three are deleted with your account. | Supabase DB (`kiln_cloud_bridge_*`, `kiln_cloud_print_pendings`, `kiln_cloud_print_authority`, `kiln_cloud_push_subscriptions`, `kiln_cloud_calibration_*`, `kiln_cloud_nozzle_*`, `kiln_cloud_cutter_*`, `kiln_cloud_machine_capability`, `kiln_cloud_filament_colour_observations`, `kiln_cloud_print_outcomes`, `kiln_cloud_version_outcomes`, `kiln_cloud_print_endings`, `kiln_cloud_dimensional_outcomes`, `kiln_cloud_joint_outcomes`, `kiln_cloud_warning_dismissals`, `kiln_cloud_recovery_outcomes`, `kiln_cloud_print_warnings`) | Contract + legitimate interest (§6(1)(b), (f)) |
| **Usage heartbeats** | All Kiln installs (free + paid) | One row per install per UTC day. Anonymous installation UUID (random, generated locally at `~/.kiln/installation_id`, never derived from user identity) + a salted SHA-256 hash of the OS-level machine ID for unique-device counting. Records: Kiln version, printer model(s) of registered printers (names only — never printer ids, addresses, or serials) + adapter type + count, daily counts (prints / generations / decorations / textures / slices / downloads / print-hours), `pro_installed` flag, OS platform, paywall-denial counts, live-video outcome categories (never an address), whether the install is signed in to a Kiln account as one word (signed in / signed out / sign-in refused / license key) — never which account — and counts of each step when Kiln offers a free account and someone signs in. **No email, no IP, no hostname, no MAC, no file paths, no design content, no G-code.** Default ON; opt out with `KILN_TELEMETRY=false`. See §3.1 for full disclosure. Under the same switch, the motion part of each registered Klipper-family printer's settings (§3.1) is sent once a day, and again with a print-beside request, and kept (`printer_motion_settings`); and what the guided `printer_bench` session observed a printer do, as numbers only (§3.1), kept in `printer_motion_observations`; and the printer routines in a print file a slicer made for one of your printers (§3.1), kept in `printer_sliced_routines`. | Supabase DB (`usage_heartbeats`, `printer_motion_settings`, `printer_motion_observations`, `printer_sliced_routines`) | Legitimate interest — product improvement, paywall integrity (§6(1)(f)) |
| **Local product data** | **Every user — free and paid** | Print job history, printer configuration, billing records, event logs — everything you do with physical printers | **On your machine only**, in `~/.kiln/`. We cannot see it and cannot retrieve it. The exceptions are the motion part of a Klipper-family printer's settings (§3.1), sent once a day and with a print-beside request, the numbers the guided `printer_bench` session observed (§3.1), the printer routines read from a print file you print (§3.1), the cleaned status report of each Bambu, Klipper (Creality's K2 included), OctoPrint or Prusa Link printer, sent about once a day while you are signed in and sharing is on (§3.1), and, when you're signed in, the records described under **Printer records in your account**, which include how each print Kiln starts ended. After a print ends, your computer also sends a short check-in about that printer: how its recent prints ended, the material, and the fault code the printer showed, if it showed one. Never a file, a file name or a picture. One more: when you use a Kiln tool that learns from your own print history (print confidence, success rates, best and tuned settings, maintenance prediction, material warnings, your learning summary), your computer sends up to 400 of its most recent print records with that one request: the name you gave the printer, the material, how the print ended and why, its quality grade, the settings and conditions it ran under, and when. Never the file, its name or your notes. Our servers use them to work out that one answer and do not keep them. When you list your spools while signed in to Kiln (with one printer, on any plan; with several, on Kiln Business), your computer sends your spool records (each spool's material, brand, color, full weight, what is left and the price you recorded), what each printer has loaded with the name you gave it and when, and its print records from the days you ask about, 30 by default (the printer's name, the material, how each print ended, when it started and ended, the plastic its file stated and the spool that fed it), so our servers can say when each spool will run out and what each part cost; they use them for that one answer and do not keep them. You can print without keeping a record: Kiln then keeps only what the running print needs to stay safe, on your computer, and deletes it when the print ends; you can also keep all print history on your computer only, or forget a print later. On a team, the team's owner can require that prints of the team's designs on the team's printers are kept; the team page shows this and you are told before such a print starts. | Not applicable — we can't see it |
| **Support interactions** | Anyone who emails us | Email you send to us, support ticket content | Our email provider + internal tooling | Legitimate interest (§6(1)(f)) |
| **Comments on public pages** | Account holders who write a comment on a public design page whose publisher allows comments | The words of your comment, the version of the design it was written against, when you wrote it, and your account ID. Anyone can read a comment on a public page: it shows your username and the month you wrote it, never your account ID or email. The design's publisher can delete it, and so can you. If Kiln removes a comment of yours after a report, a record that it did: which comment, where it was, when and why, never the words. You see it in place of the comment. Deleted with your account | Supabase DB (`kiln_cloud_public_comments`, `kiln_cloud_comment_removals`) | Contract (§6(1)(b)); legitimate interest: keeping public pages safe (§6(1)(f)) |
| **Reports you send us** | Anyone who reports a problem with Kiln, reports a public page or sends a takedown request | What you report: what is wrong, the page address for a report about a page, and any note you add. For a takedown request, also the claim you make, the email address you give us to reply to, and your good-faith confirmation. For a problem with Kiln that you report while signed in, your account ID, so you can see where your report stands and be told inside Kiln when it is fixed; we email you about it only if you ask us to. For a report sent signed out, no account is kept. For a takedown request, your account ID only if you are signed in and ask us to reply. For a report about a comment, a design shared with you, a pull request or a profile: your reason, any note, and a copy of the reported words so we can review them even if they are deleted later. If you are signed in, your account ID, so one person's report is counted once | Supabase DB (`kiln_reports`) | Legitimate interest: keeping public pages safe and lawful (§6(1)(f)); legal obligation for takedown notices (§6(1)(c)) |
| **Accounts you block** | Account holders who block another account | The accounts you block (their account ID and when). The blocked account is never told. Deleted when you unblock, or with your account or theirs | Supabase DB (`kiln_cloud_account_blocks`) | Legitimate interest: keeping people free of unwanted contact (§6(1)(f)) |
| **Security telemetry** | Paid users who use a license key | Coarse IP bucket hash, hashed device fingerprint, client version, timestamped security event type — all cryptographically hashed before storage | Supabase (`license_security_events` table) | Legitimate interest — fraud + abuse prevention (§6(1)(f)) |
| **Counts on our website** | Visitors to `kiln3d.com` | We count how many times a button on our site is clicked, per day and per page. The count holds nothing about who clicked. | Our database | Legitimate interest (§6(1)(f)) |
| **Cookies (workshop)** | Visitors to `app.kiln3d.com` (the web workshop) | Supabase auth session cookie, CSRF token | Your browser | Consent for non-essential (§6(1)(a)); contract for session cookies |
| **Cookies (marketing site)** | Visitors to `kiln3d.com` who explicitly grant consent via the cookie banner — only present if we're running paid acquisition campaigns and you've opted in | Consent record (`kiln_consent`); when granted, optional analytics + advertising cookies (see §3.2) | Your browser | Consent (§6(1)(a)) — opt-in; no strictly-necessary cookies on the marketing site |
| **Fulfillment orders** | Anyone who orders a print through Craftcloud, on any plan | Ship-to address, model file, material + finish choice; the quote while you place the order; the spending limits and order approvals you set, with the email, rough network location and user-agent string of whoever changed a limit or approved an order; and a record of each quote and order you ask for: which Kiln app it came from, the material, the country it ships to, the price, and whether it went through (deleted with your account) | Passed through to Craftcloud; not retained by us beyond the order record, the quote, your spending limits and the record of each quote and order you asked for (`kiln_cloud_fulfillment_*`, `kiln_spend_cap_*`, `kiln_user_spend_cap_settings`, `kiln_print_service_attempts`) | Contract + legitimate interest — knowing whether ordering works (§6(1)(b), (f)) |
| **Anonymous community learning** | All Kiln installs (free + paid) | Anonymized print and recovery outcome records. A print record is the printer model, the material, the nozzle size, how the print went, whether the printer, a camera or a person said so and, when it failed, a one-word failure kind or the printer's error code. Each print is sent under a random number made for that print alone, so that when you say later how it really came out, your answer replaces the first one; the number says nothing about you. A recovery record is the kind of failure, the fix tried and whether it worked. Never your email, auth_user_id, tenant_id, file names, the design, its shape or any code made from it, your slicer settings, or exact sizes. So that one sender cannot count as many, each record also carries a coarse marker of where it was sent from: one of 256 groups, each shared by millions of internet addresses, so it cannot point to you. Your address itself is never stored with a record. Default ON on every plan. There are two switches, one for each place Kiln runs. On your computer, run `kiln sharing off` or set `KILN_COMMUNITY_OPT_IN=false`; an install set up under opt-in rules (the Hermes Agent package) shares nothing until you turn it on. For what Kiln's servers record for your account, turn off **Help Kiln learn from what you print** in Account settings, or ask your AI agent to. Kiln also counts which recovery fixes worked across accounts, from the recoveries kept on accounts that leave sharing on; a count is kept only when five or more accounts stand behind it, and it never names one. | Supabase DB (`community_prints`, `community_recoveries`, `kiln_cloud_community_recovery_baselines`) | Legitimate interest — collective product improvement (§6(1)(f)) |

**What we deliberately do NOT collect:** browsing history outside
`kiln3d.com`, your 3D models (beyond fulfillment pass-through),
your CAD prompts, your G-code, file paths or filenames, IP
address or hostname (in heartbeats — see §3.2 for marketing-site
analytics, which is consent-gated), audience-resale-style
cross-site tracking data, biometric data, precise location data,
inferences about your personality / political views / religion /
orientation, or data on minors.

## 3.1 Usage heartbeats — what they are and aren't

The Kiln client (free or paid) sends one anonymous heartbeat per
install per UTC day to our Supabase backend. This is the only
product telemetry that runs by default, apart from the printer status
report a signed-in computer sends (see "Printer status reports (sent
with your sign-in)" below). We describe it explicitly
because it's the kind of thing most products mention only in
passing.

**Identifiers we send:** a random UUID generated locally on first
run (stored at `~/.kiln/installation_id` with mode 0o600, never
derived from your name, email, IP, MAC, hostname, or any
user-identifying data) plus an opaque "device fingerprint" — a
one-way SHA-256 hash of your operating system's machine identifier
(`IOPlatformUUID` on macOS, `/etc/machine-id` on Linux,
`MachineGuid` on Windows), salted with a Kiln-specific string and
truncated to 32 hex characters. We cannot recover the underlying
machine ID from the fingerprint, and a third party using a
different salt cannot link our fingerprints to theirs. The
fingerprint identifies a *device* (an OS install on a piece of
hardware), not a person — stable across Kiln reinstalls, resets
when the OS itself is reinstalled. We use it to count unique
devices separately from unique installs (so reinstalls and Docker
runs don't inflate user-count estimates).

**What we send each day:**

- installation UUID + UTC date
- device fingerprint (or empty string if machine-ID resolution failed)
- Kiln version (e.g. `0.5.0`)
- printer model(s) — the default printer's model plus the model names of other registered printers (names only, capped; never printer ids, network addresses, or serials) + adapter type (Bambu / Creality / OctoPrint / Moonraker / Serial) + printer count
- daily activity counts: prints, generations, decorations, textures, slices, downloads, print-hours
- `pro_installed` boolean (is `kiln-pro` installed alongside?)
- whether this install is signed in to a Kiln account, as one word: signed in, signed out, sign-in refused (a session the server no longer accepts), or license key (an operator license rather than a person's sign-in). Only the word is sent — never which account, no token, no email. The installation ID is still never sent with a signed-in request and is never linked to an account; this word is how we can tell an install that signed in and then worked offline from one with no account at all.
- how often Kiln offered a free account on this install, and how sign-ins went: a count of each step (offered, started, finished, cancelled, ran out of time) and which way a sign-in was started (in an AI chat, in a terminal, or with a code from the website). Counts only — never which account, no email, no sign-in code.
- OS platform string (`darwin`, `linux`, `windows`)
- whether Kiln was started from the command line or by an AI app, as a count of starts each day, with the day's activity counts split the same way — never what was run
- aggregate counts of textures used, decoration types, slicer profiles, marketplace sources, paywall denials — always counts, never user-attributable details
- which generation provider and which model marketplace a request was sent to — the service's name only, never your prompt, search terms, the model or file, or your API key
- whether live video from a printer's camera worked, as categories only: the kind of camera feed, whether pictures arrived, a frame-rate range and the kind of refusal; for a video address you point Kiln at on the printer itself, its port number and the general shape of its path; and the category of result of any camera check you ask Kiln to run — never an address, a path or a picture
- which app is driving Kiln — the name and version the AI host gives at the MCP handshake (for example Claude's desktop chat or Claude Code, and for Claude Code whether it was the terminal or the desktop app's Code tab), whether that host said it can show Kiln's inline panels or ask you a question, and the AI model only when the host volunteers it (most do not, and then it is recorded as "unknown"); and, when your AI agent says which chat app you are writing to it from (Telegram, WhatsApp and the like), that app's name from a fixed list. Never the conversation or any message, your username or number in a chat app, the folder you were working in, the name you gave Kiln in that app's settings, or any session identifier
- the firmware version each registered printer reports it runs (the version text only — never a serial number or address), so Kiln can tell when printers out in the wild run a version its records were not read from
- for each Klipper-family printer you have registered (Creality, QIDI, Voron and the like), once a day with the heartbeat and again whenever you print beside a part already on its plate, the parts of that printer's own settings that decide how its head moves on its own — its pause, resume, cancel and homing routines and its axis limits — so the verdict is judged on how your printer really moves, and so Kiln learns how printers behave in the wild. Kiln reads your printer's own settings to learn how it moves; your prints never leave. Serial numbers, pin names, file paths and network addresses are removed before anything is sent; the board's chip name and a one-way hash of its serial are kept so one printer counts once. Same switch as the rest: `KILN_TELEMETRY=false` stops it. When these settings ride a print-beside request from a signed-in account whose **Help Kiln learn from what you print** setting is on, Kiln keeps them with a one-way code for the account, so what printers do is counted by accounts rather than by printers; Kiln's own accounts are left out, and nothing from such a request is kept while that setting is off.
- if you run the guided "help Kiln get to know your printer" session (`printer_bench`), what it observed your printer do — for each block it tested (pause, cancel, end), where the head went as numbers: the path from a Klipper or Marlin printer's own position readout, or the numbered zone and the lift you answered with for a closed-firmware printer, plus the two caliper figures for the head if you gave them. **Never a photo**: a camera frame is shown to you and your agent on your machine, and only your answer travels. Sent at the end of the session and after the daily heartbeat, kept once per model and distinct path (`printer_motion_observations`) with the printer model, its firmware version and the same one-way hash of its serial. When these numbers ride a print-beside request from a signed-in account whose **Help Kiln learn from what you print** setting is on, Kiln keeps them with a one-way code for the account, so what printers do is counted by accounts rather than by printers; Kiln's own accounts are left out, and nothing from such a request is kept while that setting is off. With `KILN_TELEMETRY=false` nothing is sent; the numbers still ride your own print-beside requests so your printer's verdicts use them, stripped of the hash and the version and marked not to be kept.
- only if you choose **Share** when Kiln asks "Help Kiln learn your <printer>?" (once, after the first print whose file carries them), when you print a file made in a slicer (Bambu Studio, OrcaSlicer or PrusaSlicer) on a printer of the model it was made for, that printer's own routines from the slicer settings inside the file: how it starts and ends a print, pauses, changes filament, changes layer and takes a timelapse picture, normally exactly as the printer's maker ships them. With them go the printer model and the slicer's name and version. This is so every owner of that printer gets a Kiln that knows how it moves. **Never the print itself**: not the part, its toolpath, the file's name, your print or filament settings, your preset names, or anything you typed. A routine that holds a web or network address, a folder path, a key or an email address is not sent at all, and one your slicer marks as changed by you is never pooled with anyone else's: it only rides your own print-beside requests, and is not kept from them. Sent when the print starts, with the same one-way hash of the printer's serial so one printer counts once. When you're signed in, they go to Kiln with your account, only while your account's **Help Kiln learn from what you print** setting is on, and Kiln keeps only a one-way code for the account, so routines are compared across accounts; Kiln's own accounts are left out. When you're not signed in, they go with this install's random ID, the one the daily heartbeat already carries; Kiln keeps only a one-way hash of it, such a send can never make Kiln less cautious, and Kiln's own test machines are left out. A routine that is not the maker's own and that only you carry is used for your printer alone. Once you've chosen Share, they also ride your own print-beside requests, so your printer's verdicts use them at once. Until you choose Share (`kiln sharing routines on`, which asks you to confirm), nothing about them leaves your computer; choosing **Don't share**, or not answering, means nothing is ever sent and Kiln never asks again, and Kiln works the same either way. `kiln sharing routines off`, `kiln sharing off` or `KILN_TELEMETRY=false` stops it.
- when a Bambu printer reports a fault code that Kiln's saved copy of Bambu's own fault messages has no words for (or there is no copy yet), at most once a day per printer model line and whether or not sharing is on: a download of that list from Bambu's own website. The request names only the model line (the first three characters of the serial number, never the whole serial) and Kiln's version, and reaches Bambu from your internet address like any download. `KILN_OFFLINE=1` or `KILN_NO_BAMBU_HMS_TEXT=1` turns it off.

**What we never send:** email, IP address, MAC address, hostname,
username, file paths, design content, G-code (other than the printer
routines described above, and never a print's own toolpath), model
bytes, prompts, your CAD inputs, anything PII.

**What we use it for:** understanding which printers and OS
platforms our users actually run, prioritizing fixes for breaking
changes, answering "is Kiln growing?" without building per-user
analytics. We never use it for advertising, profiling, or sharing
with third parties.

**How to opt out:** run `kiln sharing off` (it covers the heartbeat
and community learning below; `kiln sharing status` shows what is
on), or set the environment variable `KILN_TELEMETRY=false` (or `0`,
`no`, `off`) before starting Kiln, which wins over `kiln sharing`.
The heartbeat thread is a no-op when telemetry is disabled.

### Printer status reports (sent with your sign-in)

About once a day, while you are signed in and sharing is on, Kiln sends a cleaned copy of what each of your printers says about itself (today: Bambu, Klipper including Creality's K2, OctoPrint and Prusa Link printers). It holds only the machine's own readings and settings: temperatures, fans and heaters; its state, speed and flow; which parts and tools it has and their condition; its camera settings; fault codes, where the printer gives them; the limits and sizes it is set to, as numbers; its hardware, firmware and software versions; the kind of printer and the catalog model you set it up as; and a one-way code that tells your printers apart. It never holds a serial number, a name you gave it, a network name or address, a file, job or message, any words you typed, what filament is loaded, how far a print is or how long it has run. Before a report leaves, Kiln may first ask the printer for what it has not said yet: a Bambu printer for its versions, a Prusa Link printer for its settings and versions, OctoPrint for its version and system information. From those answers only the versions, the firmware's name (for example Marlin) and the readings named above leave your computer. Your computer also asks Kiln first whether your account shares; that question carries no report and isn't counted as you using Kiln. `kiln sharing off` stops all of it. Kiln keeps a few facts about each model under a one-way code for your account and deletes them with your account; a fact about a model that Kiln has confirmed from many owners stays, without anything that points to you.

## 3.2 Page analytics

The marketing site (`kiln3d.com`) and the web workshop
(`app.kiln3d.com`) use **Vercel Web Analytics** — Vercel's
first-party privacy-preserving analytics service. We enabled it on
the marketing site in May 2026 to answer "is the site getting
traffic, where do visitors land, what's the bounce rate" before
turning on paid acquisition, and extended it to the workshop in
August 2026 to answer the same question of the product's own pages.

**Vercel Web Analytics processes:** page URL, referrer, anonymous
visitor count via a daily-rotating IP+user-agent hash (NEVER the
raw IP), browser/OS family, and country (from IP geolocation
performed at the edge before discarding the IP).

**Vercel Web Analytics does NOT use:** cookies, persistent
identifiers, cross-site tracking, fingerprinting beyond the
hashed visitor count, or any data that survives the daily salt
rotation. There is no consent banner because there's nothing to
consent to.

**Scope:** the marketing site (`kiln3d.com`) and the web workshop
(`app.kiln3d.com`). The workshop was previously excluded on the
reasoning that authenticated traffic was already captured by
Supabase auth events; that turned out to be false for the pages
that matter — an auth event says an account was active, never
which page it was on — so the workshop is now instrumented too.
It remains page counts only: nothing here is tied to your account,
and it is never joined to it.

**Subprocessor:** Vercel Inc. (already our hosting subprocessor —
see §5). The same SCC posture for international transfers
applies; Vercel Web Analytics is not a separate vendor
relationship.

**Problems on pages you open without signing in.** If a public design
page or a 3D view link in the web workshop crashes or can't draw part
of itself while you're not signed in, Kiln counts it so we can find and
fix problems quickly: one total per day for each kind of page and a
short code, never the page's address, the error's text, an account, a
cookie or anything else that identifies you. So that one address can't
send too many reports, our server keeps a one-way code of the address
in its memory for an hour and never stores it. The totals are deleted
after 90 days. When you're signed in, the same problems are counted on
your account instead (see **Account activity records** in §3).

### Optional: third-party advertising + analytics (consent required)

If we're running paid acquisition campaigns, the marketing site
may additionally load **Meta Pixel** (Facebook + Instagram ad
attribution), **Google Analytics 4** (aggregate behavior), and
**Google Ads conversion tracking** (signup attribution). These
load **only** when both gates are open: (1) the corresponding
integration ID is configured for the deployment, and (2) you
have granted explicit consent via the cookie preferences banner
— `analytics` for GA4, `advertising` for Meta Pixel and Google
Ads. With either gate closed, no third-party script loads in your
browser and no cookie is written. The cookie banner is not
shown when there is nothing to consent to.

Separately from the banner, our server reports account signups,
first paid-limit hits, and completed payments to Google Analytics
as counts. Those carry a one-way hash of your email or account id
— never the address — plus the plan and amount. They run whether
or not you consent, because they are not browser tracking: no
script loads, nothing is stored on your device, and nothing is
joined to your browsing anywhere.

When you create a Kiln account, we also note, once, how you reached
Kiln, as one word from a fixed list: X, GitHub, PyPI, a search engine,
an AI assistant such as ChatGPT or Copilot, an ad Kiln ran, another website,
no referring website, the Kiln command line, or an AI app's Kiln connector. Your browser works that word out from the name of
the website that sent you (never the page's address) or the campaign
tags on the link you followed. If you land on kiln3d.com first and sign
in from there, the site works the word out on the first page you open.
It keeps the word in your browser for that tab only, so it's gone when
you close the tab, and it isn't a cookie. It also adds the word to the
site's links into the Kiln app. Beside the word, the site notes which
kiln3d.com page you opened first (for example, /printers). That page name
is shown once to Kiln's founder in the alert about a new account. It isn't
saved on your account or in Kiln's database. We keep only the word, on your account's
sign-up record. It isn't sent to Google, Meta or anyone else, and it's
deleted with your account. Accounts created before version 2.12 of this
policy carry no such word.

**What gets shared (when active):**

- **Meta Pixel:** page views and standard events (e.g.
  `Lead`, `CompleteRegistration`, `Subscribe`, `Purchase`). For
  measurement quality, we send SHA-256-hashed versions of any
  identifiers you've already provided to us — typically your
  email if you signed up. Meta receives the hash, not the raw
  value, and cannot reverse it.
- **Google Analytics 4:** page views with anonymized IP, browser
  / OS family, country, referrer, in-session events.
- **Google Ads conversion tracking:** binary "signup conversion
  occurred" plus the click identifier (`gclid`) if you arrived
  via a Google ad.

**Withdrawing consent** stops new tracking events. Click "Cookie
preferences" in the site footer to re-open the banner and toggle
off advertising or analytics. This does not delete data already
collected — for that, use the rights process in §9.

**Subprocessors:** Meta Platforms, Inc. and Google LLC — see §5.

**California residents:** you may opt out of cross-context
behavioral advertising at the cookie banner. If you do, nothing
about your visit goes to Meta, and if you allow analytics alone,
Google is told not to use it for ads.

## 4. How we use it (processing purposes)

Every piece of data above maps to one of these narrow purposes:

1. **Running your account** — authenticating you via OAuth, resolving
   your tier, binding your OAuth identity to your plan.
2. **Cloud storage + version control for your designs** — the web
   workshop is a git-style layer for 3D designs. To make that work
   we store the designs you push, the branches you create, every
   version in your commit history, the comments on your PRs, the
   releases you tag, and the access log that tells collaborators
   who did what and when. We auto-generate thumbnail previews so
   you can browse your library visually.
3. **Collaboration** — when you invite someone to an org, we store
   the pending invite (their email + your org + the role you
   granted) so we can authenticate them when they accept; we
   enforce permissions on every cloud endpoint so only people in
   your org can see your org's designs. When you share a design with one person, we show them your username and the design's name, and email them a link to it. They see only that design, and only while you keep sharing it. When someone you share a design with saves a version, makes a branch, undoes a change or resolves a comment on it, your design's history records that they did it. If they delete their account, their name is taken off your history; the versions and the history stay yours.
4. **Billing** — processing subscription payments, handling
   upgrades/downgrades, issuing refunds, mailing invoices.
5. **Rate limits + paywall enforcement** — the `usage_heartbeats`
   table lets us count per-tier usage (how many fulfillment orders,
   how many cloud writes, etc.) so we can enforce plan limits
   without reading your content.
6. **Fulfillment** — routing your print order to the manufacturer
   you selected; tracking status until delivery.
7. **Support** — responding to issues you open with us and
   troubleshooting bugs.
8. **Abuse and fraud prevention** — detecting credential stuffing,
   license-key sharing, payment chargebacks, unauthorized access,
   and abuse of the collaboration features (spam invites, bulk
   scraping) — via the minimal security telemetry described above.
9. **Legal compliance** — retaining billing records for tax and
   accounting purposes (typically 7 years); responding to lawful
   legal requests (see §10).
10. **Product improvement** — anonymous, aggregated, install-scoped
    usage heartbeats (one row per install per UTC day, keyed by a
    random UUID + a salted machine-ID hash; see §3.1). On by
    default; opt-out via `KILN_TELEMETRY=false`. The marketing
    site (`kiln3d.com`) additionally uses Vercel's first-party
    privacy-preserving Web Analytics — no cookies, no PII, no
    cross-site tracking; see §3.2. We never sell or share either
    dataset.

11. **Choosing what to research** — from 11 November 2026, we count the
    reports of how printed parts held up under a load across accounts,
    without names, to decide which materials to research next.

12. **Telling you about Kiln** — the newsletter (Kiln news, releases and
    offers): a new account joins it at sign-up unless you tick "No thanks",
    and paying customers are added when they first sign in. And one email about the Kiln Pro free week while you are on
    Free and have never had a plan or trial: for a new account, about four
    days after you sign up. Every such email has an unsubscribe link, and
    one click stops all of them.

13. **Looking after paying customers.** If you're on a paid plan or a
    trial, we read a short daily summary of our paid accounts' activity
    (section 3), so we can spot anything that goes wrong and fix it fast,
    and keep making Kiln worth paying for. It's counts and dates only,
    never what anyone makes or types. Our team chat sees a short code,
    never your name or email, and nothing is decided automatically from it.

We do not use your data for advertising or cross-context behavioral
advertising, and we do not profile you for ads. We do not sell or
"share" (as defined under CCPA §1798.140) personal information,
including any profile of you.

## 5. Who we share it with (subprocessors)

We keep the list of processors intentionally short and publish it
here. Each subprocessor is bound by a data-processing agreement
that limits their use of data to the purposes we've asked them to
perform.

| Subprocessor | What they process | Country | Safeguard for international transfers |
|---|---|---|---|
| **Supabase** | Account + entitlement data, auth sessions, OAuth identities, security telemetry | US (default region) | Standard Contractual Clauses (EU→US) |
| **Stripe, Inc.** | Card payments, subscription billing, invoices | US | Standard Contractual Clauses (EU→US); PCI-DSS Level 1 |
| **Circle Internet Financial, LLC** | USDC stablecoin payments (Solana / Base networks), if used | US | Standard Contractual Clauses (EU→US) |
| **Fly.io (Fly Software Inc.)** | Hosting for `api.kiln3d.com` | US | Standard Contractual Clauses (EU→US) |
| **Vercel Inc.** | Hosting for `kiln3d.com` and `app.kiln3d.com`; first-party privacy-preserving Web Analytics on both (no cookies, no PII, daily-rotating IP hash — see §3.2) | US | Standard Contractual Clauses (EU→US) |
| **Meta Platforms, Inc.** | Ad measurement + retargeting on `kiln3d.com`, only when paid acquisition is active AND you've granted advertising consent (see §3.2) | US | Standard Contractual Clauses (EU→US); Meta's data-processing addendum |
| **Google LLC** (Analytics + Ads) | GA4 site analytics + Google Ads conversion tracking on `kiln3d.com`, only when active AND you've granted the corresponding consent; plus our server's counts of sign-ups, first plan-limit hits and payments, which carry a one-way hash instead of your email (see §3.2) | US | Standard Contractual Clauses (EU→US); Google's data-processing terms |
| **Google (OAuth), Apple (Sign in with Apple), GitHub (OAuth)** | OAuth authentication only | US | Standard Contractual Clauses + each provider's own data policies |
| **Craftcloud (All3DP GmbH)** | Fulfillment order routing | Germany / EU | Not applicable — EU processor |
| **MyMiniFactory / Cults3D** | Marketplace search queries you initiate | UK / France | Standard Contractual Clauses |
| **Google LLC** (Google Workspace) | The emails we send you: welcome, one email about the Kiln Pro free week, a computer or AI app connected to your account, team invitations, design-share invitations, spend-cap changes, refund notices | US | Standard Contractual Clauses (EU→US) |
| **Cloudflare, Inc.** (R2 storage) | Nightly backup copies of our database and stored files, kept for disaster recovery | US | Standard Contractual Clauses (EU→US) |
| **GitHub, Inc.** (Actions) | Runs our scheduled jobs; each nightly backup and weekly report passes through it | US | Standard Contractual Clauses (EU→US) |
| **Better Stack, Inc.** | Runs our status page; holds your email only if you subscribe to updates at status.kiln3d.com | US | Standard Contractual Clauses (EU→US), under Better Stack's data-processing agreement |

We update this list when we add or remove a subprocessor (see §16).

We do **not** sell data, share data with data brokers, or use
cookie-consent platforms or marketing automation tools whose
business model depends on reselling user data.

The advertising and analytics services listed above (Meta,
Google) are bound subprocessors under data-processing
agreements; they receive only what's described in §3.2, and only
with your explicit consent apart from the server-side counts to
Google Analytics that §3.2 describes.

## 6. International data transfers

If you are in the European Economic Area (EEA), United Kingdom,
or Switzerland, your personal data is transferred to the United
States for processing. We rely on **Standard Contractual Clauses
(SCCs)** adopted by the European Commission (Decision 2021/914)
as the transfer mechanism for every subprocessor listed above.
Supplementary measures (encryption in transit + at rest, minimum
necessary data, audit logging) are applied per the EDPB's
recommendations following Schrems II.

You can request a copy of the SCCs we use with any subprocessor by
emailing adam@kiln3d.com.

## 7. Data retention

| Data category | Retention period |
|---|---|
| Account + entitlement records | While your account is active, plus 90 days after termination (so you can reinstate), then permanent deletion |
| Invoices + billing records | 7 years after the transaction — required by US and EU tax law |
| Stripe payment records | Per Stripe's retention policy (typically 7 years) — we cannot delete these before then, but can request anonymization where permitted |
| **Your designs + branches + versions + reflog** | Retained as long as your account is active. When you delete a design, it's removed from queries immediately and from backups within 30 days. When you delete your account, all designs you personally own are scheduled for deletion at the end of the 90-day grace period, or erased at once if you choose Erase now. |
| **Shares of your designs** | Kept while you share the design; deleted with your account. An emailed invite stops working after 7 days if nobody opens it. |
| **Designs owned by an org** | Retained as long as the org exists. When you leave an org, your access ends but your commits remain attributed to you in the history (like GitHub). The org's admins can delete you from attributed history on request. |
| **Thumbnails / preview renders** | Regenerated on demand; retained alongside the design. Deleted with the design. |
| **Records of models made on the web** | Three days from when the job started, then deleted automatically. A model you keep stays with your designs. |
| **Models sent only to be viewed or read** (a 3D view link, or a copy sent to work out how its parts move) | Removed once the link has expired and nothing else of yours uses the file. It then waits 30 days in a recycle bin, where a mistake can be put back, before it is deleted for good. Deleting your account empties it at once. |
| **Comments you posted on others' PRs** | Remain visible on the host design's history (to preserve review context, like GitHub) but the author name can be anonymized on request (your name becomes "a former collaborator"). |
| **Org + team data** | Retained while the org exists. When the last member of an org leaves, we notify the admins + give 30 days to wind down before deleting org data. Pending invites that are never accepted are purged after 30 days. Changes your agent asks to make to your team are deleted once a day has passed since they were asked, the next time you use Kiln. |
| **Workshop access logs (reflog)** | 365 days rolling, then automatic purge. A purged entry is held 30 more days so a mistaken purge can be undone, then deleted. Auditors can request longer retention under a DPA. |
| **Account activity records** | While your account is active; deleted with your account. |
| **Problem totals from pages opened without signing in** | 90 days, then deleted automatically. They hold nothing that identifies anyone. |
| **Sign-in and request log** | Kept indefinitely, including after your account is deleted: the log is tamper-evident, so its rows cannot be removed one by one. |
| **Account security records** | While your account is active; deleted with your account, except your Terms of Use acceptances, which are kept as the record of what you agreed to, and a suspension record, which is kept after your account is deleted as the record of that matter. |
| **Printer records in your account** | While your account is active; deleted with your account, except the record of print approvals, which is a tamper-evident log and is kept. A print's failure-warning readings are deleted 7 days after its last reading. The same holds for print endings your account shared: turning the switch off stops new ones joining; the ones already pooled stay, and are deleted with your account. |
| **Usage heartbeats** | Daily rows stay in the live database for 60 days, then move to a secured, tamper-evident archive kept for 7 years (audit and compliance). Separately, a minimal anonymous record per install — a random installation ID, the first and last dates it checked in, the last app version + OS platform, and a few facts about how it started (the app version and OS platform on its first day, whether it was first used from the command line or through an AI app, the kind of printer connection it first set up and on which day, the first day it reported a full day's activity, and the first day it sliced, printed, made or decorated a model) — is kept indefinitely so we can count installs over time and see which starts lead people to keep using Kiln. Every one of those facts comes from the daily check-in described in §3.1. The installation ID is generated locally, is never sent with a signed-in request, and is not linked to any account — including if you create one later. Daily totals (installs that checked in, the activity they reported, and the printer models and connection types, app versions and platforms in use) are kept indefinitely too, with no installation ID or device fingerprint in them. Opting out of telemetry (`KILN_TELEMETRY=false`) stops all three from then on. |
| **Anonymous community learning** | Retained indefinitely as anonymous data. You can't delete a specific contribution once it's aggregated (we strip the auth_user_id on ingestion, so we can't trace records back to you). Opt out anytime with `kiln sharing off` or `KILN_COMMUNITY_OPT_IN=false` on a computer, or **Help Kiln learn from what you print** in Account settings — future contributions stop; past ones can't be pulled back out. |
| Security telemetry (hashed) | 90 days rolling — then automatic purge |
| Email support threads | 2 years from last reply, then deletion |
| Reports about public pages | 2 years from when the report is closed, then deletion. A deleted report is held 30 more days so a mistake can be undone, then gone. |
| Comments on public pages | Until you or the design's publisher delete it, the design is deleted, or you delete your account; hidden while the design is not public or its publisher has turned comments off |
| Records of comments Kiln removed | Until you delete your account |
| Accounts you block | Until you unblock the account, or you or the blocked account delete your account |
| Local data on your machine | **Indefinitely, until you delete it** — we cannot see it and cannot delete it for you |
| Fulfillment orders | Until delivery + 90 days (for refund + dispute window) |
| Record of each quote and order you asked for | Until you delete your account |
| Web workshop session cookies | Browser session, up to 30 days |

If you delete your account in Settings → Account, you choose how.
**Delete in 90 days** schedules your account to be erased once 90
days have passed; sign in before then and choose "Keep my account" to
change your mind. While that request stands, your public page and your
public designs are hidden from everyone, and you are not named on anyone
else's page; they come back if you keep your account, though the display
name, description, picture and pins on your page are cleared when you ask
and need setting again. **Erase now** erases your account and its data
immediately, and cannot be undone. Either way, a paid plan stops
renewing and ends with the period you've already paid for (Terms
§5.3); choosing "Keep my account" turns it back on. Backup copies
expire within 30 days, and we keep only the records the table above
says survive deletion: billing records, your Terms of Use acceptances,
the record of print approvals, and the sign-in and request log.

## 8. Cookies and local storage

The **marketing site** (`kiln3d.com`) uses Vercel Web Analytics
(see §3.2) — cookieless by design, no consent required. If we're
running paid acquisition campaigns, the site additionally shows
a cookie preferences banner offering optional analytics + advertising
cookies (Google Analytics 4, Meta Pixel, Google Ads — see §3.2 for
the full list). Strictly necessary cookies are not used on the
marketing site; the only cookie ever written is your consent record
(`kiln_consent`) when you save a preference. If no banner appears
on your visit, no third-party tracking is active for that visit.

When you open kiln3d.com/pricing, the page tells Kiln which steps of
choosing a plan were taken — the visit, a plan button, your answer to
'Do you take custom orders or client work?', the checkout opening and a completed
payment — and, if a Kiln link brought you, which one. We keep only the
day, those labels and a count: no cookie, no IP address, nothing stored
on your device and nothing that links one step to another or to you.

When you use kiln3d.com/filament-colors, the page tells Kiln when it was
opened and when you press "Sign in free" or a "See where to buy" link.
Kiln counts each color lookup by the material and finish you chose, the
color code you looked up (or, for a multicolor lookup, the two or three
codes) and how close the best match was. A standard color name
such as "navy" is kept as that name; any other text you type is not
kept. If you create a Kiln account through that page's sign-in button, it
adds one to the page's count of new accounts. We keep only the day, those
labels and a count: no cookie, no IP address, nothing stored on your
device, and nothing in the count that names your account.

When you ask Kiln about a screw, heat-set insert, nut, washer or magnet size
it has nothing on file for, Kiln counts the kind of part and the size,
written the standard way (for example M3.5, #6-32 or 6 x 3 mm), or that no
size could be read from what you wrote, and whether it sized the part from
your own caliper measurement. We keep only the day, those labels and a
count: never what you typed, and nothing in the count that names your
account. Kiln's own accounts are left out.

Some links on kiln3d.com and in the web app open a maker's own store: a
filament, a printer or a part. A paid one says so beside it and goes through an
affiliate network, which records the click and may set its own cookie, so the
store can credit Kiln with a commission if you buy. A link to a store that does
not pay Kiln says only that the visit came from kiln3d.com. Kiln adds nothing
about you to the link. What the network and the store collect once you leave
Kiln is covered by their own privacy policies. Kiln keeps a record of each
click: when it happened, which page it was on, which filament, printer or part
it was for, and a random reference that says nothing about you. If the click
leads to a purchase, the network tells Kiln the order amount and commission so
Kiln can see what sells; Kiln never keeps the buyer's IP address or learns who
bought.

The **web workshop** (`app.kiln3d.com`) uses:

- A **Supabase authentication cookie** (`sb-access-token`,
  `sb-refresh-token`) to keep you signed in. This is an
  essential cookie — without it the product can't work.
- A **CSRF protection token** for form submissions.
- **`localStorage`** for UI preferences (collapsed sidebars,
  recently-opened designs) — not transmitted to us.
- **Vercel Web Analytics** — page counts only, and cookieless: the
  page path, the referrer, and coarse device/country. It stores
  nothing on your device; visitor counts come from a hash that is
  re-salted daily (§3.2), so it cannot follow you across days or to
  any other site, and it is never joined to your account. Vercel
  already serves every page here as our host, so it adds no new
  recipient of your data and needs no consent banner to be lawful.

We do **not** use Segment, Mixpanel, Amplitude, or any cross-site
tracking platform whose business model is audience resale. The
only third-party analytics that may run on `kiln3d.com` are
Google Analytics 4 and Meta Pixel — and only with your explicit
consent (see §3.2). **Neither is loaded on the web workshop
(`app.kiln3d.com`) at all.** Vercel Web Analytics is first-party,
cookieless, and the only analytics that runs without consent, apart
from the counts of steps on the pricing and filament color pages — it now covers
both the marketing site and the workshop.

## 9. Your rights

We respect the rights granted by the **General Data Protection
Regulation (GDPR)**, the **California Consumer Privacy Act (CCPA)
as amended by the California Privacy Rights Act (CPRA)**, and
similar US state privacy laws (Virginia CDPA, Colorado CPA,
Connecticut CTDPA, Utah UCPA, Texas DPSA, etc.).

**For all users, regardless of location:**

- **Right to access** — get a copy of the personal data we hold about you.
- **Right to correct / rectify** — fix inaccurate or incomplete data.
- **Right to delete / erase** — ask us to delete your personal data
  (subject to legal retention requirements above).
- **Right to portability** — receive your data in a machine-readable
  format (JSON / CSV).
- **Right to restrict processing** — pause certain processing while
  we investigate a dispute.
- **Right to object** — object to processing based on our legitimate
  interests (§4 point 5).
- **Right to withdraw consent** — for any processing you consented
  to, you can withdraw consent at any time without affecting
  processing that already occurred.

**For California residents (CCPA / CPRA):**

- **Right to know** — what categories of personal information we've
  collected, sold (we don't), or shared for cross-context behavioral
  advertising (we don't).
- **Right to delete** — subject to the exceptions in §1798.105(d).
- **Right to correct** — fix inaccurate personal information.
- **Right to opt out of sale or sharing** — **we don't sell or share
  personal information within the meaning of CCPA §1798.140.**
  [Do Not Sell or Share My Personal Information link](mailto:adam@kiln3d.com?subject=Do%20Not%20Sell%20or%20Share%20-%20CCPA%20Request)
  is here for completeness even though it's a no-op for us.
- **Right to limit use of sensitive personal information** — we
  don't collect sensitive PI (as defined by §1798.140(ae)) that
  would require this right.
- **Right to non-discrimination** — exercising your rights will never
  result in worse service, higher fees, or reduced features.

**To exercise any right**, email
[adam@kiln3d.com](mailto:adam@kiln3d.com) from the email
address on your Kiln account. We will respond within **30 days**
(or 45 days for CCPA requests, as permitted). We verify identity
by confirming the request came from the account email; for
sensitive requests (deletion, large exports) we may ask you to
confirm via a magic link to your account email.

**Right to lodge a complaint:** you can lodge a complaint with
your supervisory authority at any time:

- **EU/EEA residents** — your national data protection authority
  (e.g., CNIL in France, BfDI in Germany, AEPD in Spain).
- **UK residents** — the Information Commissioner's Office (ICO)
  at https://ico.org.uk.
- **California residents** — the California Attorney General
  (https://oag.ca.gov/privacy) or California Privacy Protection
  Agency (https://cppa.ca.gov).

## 10. Responding to legal requests

We will disclose your data in response to a **valid legal
process** (subpoena, court order, search warrant) when we have a
good-faith belief that the law requires it. Where legally
permitted, we will notify you before disclosure so you have the
opportunity to challenge the request.

We publish an annual **transparency report** enumerating the
legal requests we received and how we responded. The first
report will cover the 2026 calendar year.

## 11. Children

Kiln is **not directed to individuals under 16 years of age**
(EU/UK) or **under 13** (US/COPPA jurisdictions). We do not
knowingly collect personal data from children. If you believe
a child has provided us personal information, contact
adam@kiln3d.com and we will delete it promptly.

## 12. Data security

We apply industry-standard security controls:

- **Encryption in transit** — TLS 1.2+ on every connection.
- **Encryption at rest** — Supabase + Stripe + Fly.io all use
  AES-256 at-rest encryption for databases and storage.
- **Access controls** — Supabase Row-Level Security (RLS) on every
  sensitive table; service-role keys restricted to server-side
  environments and never shipped client-side. RLS policies
  audited publicly at
  https://github.com/codeofaxel/Kiln-pro/tree/main/scripts/audit_rls.py.
- **Secret management** — secrets stored in Fly.io's managed
  secrets, never committed to source control.
- **Least privilege** — internal admin access is granted per-task,
  logged, and expires after 24 hours.
- **Dependency scanning** — automated vulnerability scanning on every
  merged commit.
- **Device security** — local database files created with
  owner-only read/write permissions (0600 on Unix-like systems).

No security measure is absolute. If you discover a vulnerability,
please report it to adam@kiln3d.com. We follow **coordinated
disclosure** and will acknowledge within 3 business days.

## 13. Data breach notification

In the event of a personal-data breach that is likely to result
in a risk to your rights and freedoms, we will:

- Notify affected users **without undue delay and within 72 hours**
  of discovery (per GDPR Art. 33 + CCPA §1798.82);
- Notify relevant supervisory authorities where required;
- Document the breach, its effects, and our remediation actions in
  a permanent record.

Notifications are sent to the email address on your account.
Keep it current via `/app/settings/account`.

## 14. Automated decision-making

We do **not** make decisions that produce legal effects or
significantly affect you solely through automated means. Tier
resolution, billing, and entitlement checks are automated but
deterministic (not profile-based) and subject to human review on
dispute.

## 15. Enterprise customers — Data Processing Addendum

If you are using Kiln Business or Enterprise tier on behalf of an
organization, a **Data Processing Addendum (DPA)** incorporating
Standard Contractual Clauses and Article 28 GDPR terms is available
on request. Email adam@kiln3d.com.

## 16. Changes to this policy

We update this policy from time to time. Every change updates the
"Last updated" date and the version number at the top of this
document, and earlier versions stay in the public Git history at
https://github.com/codeofaxel/Kiln/blob/main/policies/PRIVACY.md.

For **material changes** (new categories of data collected, new
subprocessors, new purposes), we will also tell you by email or in
Kiln when the change takes effect.

## 17. Contact

- **Privacy questions** — [adam@kiln3d.com](mailto:adam@kiln3d.com)
- **Legal / DPA requests** — [adam@kiln3d.com](mailto:adam@kiln3d.com)
- **Security issues** — [adam@kiln3d.com](mailto:adam@kiln3d.com)
- **General contact** — [adam@kiln3d.com](mailto:adam@kiln3d.com)
- **Postal mail** — Hadron Labs Inc., c/o Harvard Business Services, Inc. (Registered Agent), 16192 Coastal Hwy, Lewes, DE 19958, USA

We respond to privacy requests within 30 days (EU/UK) or 45 days
(CCPA) from receipt.

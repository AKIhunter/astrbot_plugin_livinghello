<div align="center">

# LivingHello

![LivingHello pixel robot and message decisions](.github/img/Banner.png)

[![AstrBot](https://img.shields.io/badge/AstrBot-4.29.1%E2%80%934.31.x-3a8060)](https://docs.astrbot.app/)
[![Version](https://img.shields.io/badge/version-2.11.72-3a8060)](CHANGELOG.md)

[简体中文](README.md) · **English**

</div>

Understand the topic before joining a conversation. LivingHello combines local rules,
text and visual participation decisions, then delegates replies to AstrBot's native model and persona.
It supports message fragments, image evidence, reply segments, quoting, TTS and separate image generation.

Input understanding, persona isolation and outage replay are implemented within LivingHello.
See the [independent runtime guide](docs/independent-runtime.md) for freshness and delivery boundaries.

## 🎯 What it does

| Goal | Feature |
| --- | --- |
| Join a conversation at the right time | Local rules, text and visual classification, and a score threshold |
| Reply naturally | Fragment merging, quoting, bubbles, and native TTS |
| Find the right controls | Seven steps with direct links to the console settings |
| See why a reply did or did not arrive | Automatically refreshed decision, tool, and delivery trace |

<a id="quick-start"></a>

## 🚀 Quick start

1. Install on AstrBot 4.29.1–4.31.x and open the `guard` page.
2. Open **快速开始** (Quick Start) and review the gate mode, classifier, reply scope, and native reply model.
3. Adjust reply behavior, media, integrations, and outage recovery as needed. Set the persona in AstrBot.
4. Save your changes, send a message in a test conversation, and check its decision and delivery in Recent Decisions.

> Quick Start opens the relevant setting without editing, saving, or running a probe. Open it again to resume where you left off.

**Contents:** [Modes](#modes) · [Image generation](#image-generation) · [Documentation](#documentation) · [FAQ](#faq) · [Compatibility](#compatibility) · [Release notes](#release-notes)

<a id="modes"></a>

## 🧭 Modes and delivery

`enforce` stops reply generation on a silent decision; `shadow` records the decision and continues native generation.
The classifier follows the conversation model when left unset. AstrBot assigns the actual native configuration to each conversation.
A text probe calls the classifier but does not generate or send a reply.

<a id="image-generation"></a>

## 🎨 Image generation

Image generation runs after the text reply. Persistent receipts distinguish preparation, generation and sending.
LivingEmotion 0.6.1 can bind and settle the original image promise. Successful substitutions are scoped to
the actual provider, model and protocol; unknown generation or delivery is not blindly repeated.
`sent` records sending-interface acceptance, not user read confirmation.
Prompt adjustments allow 0–10 attempts, constrained by LE's remaining retry budget.
LE can close or cancel suspended tasks without repeating unknown image requests.
Use scene rules for framing and camera position, and prompt mappings for individual words. Each editor saves separately.
Saying “the camera is too close” records feedback. Ask for another picture to redraw it, then confirm whether the change worked.
If several pictures arrived together, reply to the one you want to change.
You can also ask to change the latest delivered image directly, such as “switch to black stockings” or “move the camera back”; the latest delivered image in this conversation is used as the reference, and strict requests never fall back to text-only redraws.
The console automatically shows active rule counts, their source and validation failures.
Manual rules, LE proposals and historical substitutions share the same scene checks.
See the [logic diagrams](docs/image-prompt-mapping.md#加载与校验逻辑) and
[interactive example](https://akihunter.github.io/astrbot_plugin_livinghello/image-mapping-flow/).

Open Prompt Injection to review and edit all presets, including the image call order and tool description; saved text takes effect on the next request, with concise built-in defaults. Private image mappings, style and learned data remain local.

<a id="documentation"></a>

## ⚙️ Documentation

| Documentation | Contents |
| --- | --- |
| [Usage](docs/usage.md#打开控制台并保存) | Quick Start, native models, segments, and diagnostics |
| [Configuration](docs/configuration.md) | Every field, default, location and effect |
| [Architecture](docs/architecture.md) | Message, decision and delivery flows |
| [History context](docs/history-context.md#主回复模型的lh短流水) | Independent history limits and compact reply context |
| [Prompt mapping](docs/image-prompt-mapping.md) | Bounded repairs and learned substitutions |
| [Image receipts](docs/image-delivery-receipts.md) | Persistent facts and original promise settlement |
| [Diagnostic export](docs/diagnostics.md) | Last 72 hours, redaction, admin download and automatic retention |
| [Decision details and replay](docs/decision-details.md) | Trace status, original input/output, and replay |
| [Development](docs/development.md) | Modules, interfaces and offline tests |
| [Documentation index](docs/README.md) | Current documents |
| [Changelog](CHANGELOG.md) | Historical changes |

<a id="faq"></a>

## ❓ FAQ

- If a conversation still uses the old model after saving, check which configuration AstrBot assigned to it.
- If image generation or delivery is unknown, check the request and its receipt before trying again.
- See the [fallback guide](docs/reply_fallback.md) for model failure and retry behavior.

<a id="compatibility"></a>

## 🧩 Compatibility

Requires AstrBot 4.29.1–4.31.x. LivingEmotion and LivingMemory are optional.

| Platform | AstrBot adapter | Scope |
| --- | --- | --- |
| QQ (OneBot v11, such as NapCat) | `aiocqhttp` | Group/private decisions, fragment merging and replies; QQ ID lists, admin notifications and recall protection |
| Telegram | `telegram` | Common decisions, fragment merging and replies; offline session-isolation and delivery-guard tests |
| Discord | `discord` | Common decisions and replies; offline delivery-guard tests |

Telegram and Discord have not completed live send/receive tests. Delivery depends on adapter capabilities, and QQ recall protection requires a OneBot recall notice during the fragment wait. See [platform features and limits](docs/usage.md#平台功能与限制). Use the [redacted diagnostic bundle](docs/diagnostics.md) when sharing support data; recorded classifier inputs can contain conversation text.

## ⌨️ Commands and interfaces

Open `guard` to configure the plugin. See [development and maintenance](docs/development.md) for management commands, permissions, and public interfaces.
Classifier, vision, TTS and image requests can incur provider charges.
Developer: [AKIhunter](https://github.com/AKIhunter). Feedback QQ group: 991350637.

<a id="release-notes"></a>

## 📜 Release notes

**2.11.72** Promises that waited because the prompt-text model was unavailable (`prompt_text_*`) are no longer stuck forever: rescheduling or a follow-up retries drafting/rewriting, and once the model recovers or falls back they continue to generate; while still unavailable they keep waiting without consuming an edit attempt. See the [changelog](CHANGELOG.md).

**2.11.71** Prompt-text requests now retry on errors and only successful returns count as a use; after retries fail LH temporarily falls back to the session's main chat model, probes the configured model in the background, switches back when it recovers, and alerts admins with the config item and remediation if it stays down. See the [changelog](CHANGELOG.md).

**2.11.70** Refactor: repairable-failure rules now live once in `guard_image_failure.py` (the promise module's private copy is gone), the two duplicate rewrite-retry branches in `_request_round` are merged into one linear flow, and bound promises now mark prompt-invalid `provider_error` consistently. See the [changelog](CHANGELOG.md).

**2.11.68** When upstream rejects the prompt as invalid (`invalid_request_error`), LH no longer stops after one try: it applies verified rewrite rules and then the revise model up to the batch limit; exhausted promise batches are rescheduled by LE. Regular requests now record and use their own reservation for reference fallback. See the [changelog](CHANGELOG.md).

**2.11.67** QQ private replies retry a stalled quoted image download once and ask for the original if it remains unavailable.

**2.11.66** Deferred image receipts reflect the reference used. An explicit safety rejection stops the job and preserves the actual attempt count.

**2.11.65** Image recovery now checks the original handoff, account and session after a persona revision. Failed checks produce an explicit notice.

**2.11.63** Image follow-ups distinguish ambiguous targets, missing references and unknown outcomes. Keep image attempts and reference context across retries. Match a single relevant photo within ten minutes, reuse its description for fallback and honor the configured request timeout.

**2.11.61** When the user only asks about progress (e.g. “where is the photo?”), the main model just passes `followup_id` with `prompt` left empty; the plugin restores the original picture once instead of asking the user to describe or change it again. See the [changelog](CHANGELOG.md).

**2.11.60** When an image request with a reference is rejected as invalid, LH now retries on its own: first swapping a downloaded reference for the local original, then dropping the reference and redrawing from the original description; failures carry the fallback count to LE. See the [changelog](CHANGELOG.md).

**2.11.59** Sent-image receipts now anchor photos: quoting a photo the bot sent reuses the scene description saved with it instead of calling vision again. When the upstream does not support image edits, LH first merges the original description (receipt, then any vision result from this turn, then one fresh vision call) into the prompt before redrawing with text only, and says so honestly. See the [changelog](CHANGELOG.md).

**2.11.58** When editing a photo the bot itself sent, LH now uses the local original instead of the platform-hosted copy downloaded from its URL, which the upstream rejected with `invalid_request_error`; upstream error messages are now logged (addresses stripped). See the [changelog](CHANGELOG.md).

**2.11.57** Once a quoted photo has been recovered, material arguments of the image tool call are normalised to "use this quoted image", so wording differences no longer get the call rejected at the entry; every tool call now logs its effective arguments and result. See the [changelog](CHANGELOG.md).

**2.11.56** When a quoted message is itself a quote (quote inside a quote), the images that the understanding module already fetches by message id are now also handed to the reference-image flow, so edits can use the inner photo; receipt recovery also matches the inner quoted message id. See the [changelog](CHANGELOG.md).

**2.11.55** Scheduled jobs (such as the daily morning selfie) no longer have their image tool call rejected when the model passes `material_choice=new`; it runs as `existing`. When a quoted bot image cannot be localized by the host, LH now recovers it from the sent-image receipt before the main model sees the request and tells the model the photo was recovered, instead of letting it answer with plain text. Every parameter rejection at the tool entry is logged. See the [changelog](CHANGELOG.md).

**2.11.54** recovers the reference image from the sent-image receipt when the host cannot localize a quoted image (only the QQ file name survives): it matches the quoted message id against `image_receipts.platform_message_id` and uses the local generated file, so reference requests no longer fail immediately. Missing references now record an explicit `reference_missing` failure instead of `result_unknown`, the preflight resolves and stores the reference before binding a promise, and a resumed quote keeps the full fresh scene description. See the [changelog](CHANGELOG.md).

**2.11.53** lets a failed receipt resume when its scope hash changed across restarts (same `promise_id` and `failed` status), instead of returning to waiting immediately. See the [changelog](CHANGELOG.md).

**2.11.50** includes the current prompt hash and history length in the promise rewrite cache key so a re-run of the same round never reuses proposals made for an older prompt. See the [changelog](CHANGELOG.md).

**2.11.49** stops discarding long rewrite proposals: the substitution cap rises from 8 to 32, and scene checks now drop only the pairs that change protected scene points while keeping the remaining equivalent pairs; rewrite instructions ask to touch only filter-triggering words. See the [changelog](CHANGELOG.md).

**2.11.48** syncs the production material-choice tool parameters and completes reference-image promise binding/resume: the tool allows `promise_id`/`followup_id` with `use_reference`, stores the reference image and passes `reference_asset` through binding and follow-up so LE reschedules or adjustments keep using the same reference. See the [changelog](CHANGELOG.md).

**2.11.47** keeps context across rounds when LE reschedules a reference-image request: the uploaded reference image is saved per task and restored on later rounds, and the last rejected prompt, rejected fingerprints and rewrite history survive so the rewrite model keeps seeing what was already tried; the reference flag is no longer turned into plain text-to-image. See the [changelog](CHANGELOG.md).

**2.11.46** fixes prompt rewrites being wrongly rejected by scene-point or format checks (phrase replacements may contain punctuation; knee and leg synonyms are normalized) and gives every rewrite the original request, reference-image flag, remaining attempts and prior failed proposals instead of starting from scratch. See the [changelog](CHANGELOG.md).

**2.11.45** restores saved image call order and tool description text, removes the daily prompt-model call cap (usage is still counted), lets you edit the latest delivered image directly, keeps the original reference chain when a promised image is rescheduled, advances an already prepared image on an empty reply without double-starting, and adds a redacted image execution audit log. See the [changelog](CHANGELOG.md).

**2.11.44** adds scene rules, feedback on delivered images and redraws on request. The image call order and tool description now use fixed instructions. Their switches still work and saved text is retained. Edit scene rules to change the picture instead.

**2.11.43** makes each image-promise reschedule re-draft the prompt from the original request with the fixed character card, stops retry receipts already owned by a promise from being handed off again as new failures, and extends the post-image review to promise deliveries. See the [changelog](CHANGELOG.md).

**2.11.40** fixes prompt drafting truncation and empty replies when reasoning tokens consume the output budget (the cap is raised to the router ceiling of 131072); truncated drafts and refusal text no longer reach the image model. It also adds default full-body framing, preserves user-specified stocking colors such as black, and fixes the missing subject after repair and punctuation-only image replies. See the [changelog](CHANGELOG.md).

**2.11.39** keeps the LivingHello character card when a follow-up image changes only clothing, pose, or framing. New subjects do not inherit the LivingHello appearance. See the [changelog](CHANGELOG.md).

**2.11.37** adds pose variety guidance to the image prompt templates and tool parameter description: when the user does not specify a pose, action, camera angle, or composition, the model should actively choose one different from the latest 1–2 images in this conversation instead of repeating the previous image; use the user's specified pose or action when given. First-attempt raw prompts, the 45-second per-request timeout, and the existing retry policy remain unchanged. See the [changelog](CHANGELOG.md).

**2.11.36** removes the built-in `logging` module dependency from the diagnostic log collector and attaches it through the host logger's handler protocol instead; captured plugin runtime logs, host stop-propagation markers, and pipeline warnings keep the same scope and output. See the [changelog](CHANGELOG.md).

**2.11.35** aligns the image tool's `followup_id` description with LE rules: after the user provides a new image or a specific change, failures clearly known not to have started (content rejection, interface error, rate limit, quota exhaustion) can resume the same item with a fresh schedule and budget; unknown outcomes and delivery-unknown results still require verification and cannot be force-resumed. See the [changelog](CHANGELOG.md).

**2.11.34** fixes image handoff for forwarded chat bundles. Replies reuse downloaded images, retain recognized text from failed images, and keep failed links out of the reply request. See the [changelog](CHANGELOG.md).

**2.11.32** lets other plugins register a direct private send through `note_outbound_message`; LivingHello injects it once as a temporary block on the next request and consumes it. Notes are isolated per UMO, capped at 8 entries with a 30-minute TTL, deduplicated by message ID or source+text, and logs never include the body. `astrbot_version` is widened to `>=4.29.1,<4.32` to support 4.31.x. See the [changelog](CHANGELOG.md).

**2.11.31** feeds merged-forward images into the reply gate so a judge-model image request no longer reports `image_unavailable`; steering is restricted to the same owner inside the fragment window, while other senders or out-of-window messages become separate turns; cron `send_message_to_user` sends pure text with the reply segmentation policy, leaves attachments intact, and retries only unsent segments after a partial failure. See the [changelog](CHANGELOG.md).

**2.11.30** fixes retries being cancelled by an out-of-window new message misclassified as `context_changed`: retry now uses `_stale_reason` only, so it stops only for recall, expiry, or a same-owner supersede inside the watermark window, and keeps retrying outside the window. Also fixes one inbound message incrementing `context_revision` twice. Read-only production logs confirm the original request ended as `CancelledError`/`aborted`; the full offline suite has 0 new failures. See the [changelog](CHANGELOG.md).

**2.11.29** fixes `find_current_runner` failing to locate the active runner on AstrBot 4.30.2, which left `reply_retry` at `uncollected/unsupported_runner` and disabled the primary first-output timeout and retries. The resolver now prefers the runtime/session table carried by the run context, then verifies run-context identity and runner capabilities; the legacy stack scan remains as a fallback and accepts public, internal, and native internal step frames. Diagnostics now distinguish "runner not found" from "runner capability incompatible". Adds 6 regression tests with zero new failures in the full offline suite. See the [changelog](CHANGELOG.md).

**2.11.28** turns the pre-gate off by default, so no extra judge-model call is made; only the final gate and the normal reply path remain. On upgrade, an explicitly enabled `fragment_pre_gate_enabled` is switched off once and a `config_migration_version` marker is written; re-enabling it manually afterwards stays enabled. See the [changelog](CHANGELOG.md).

**2.11.27** makes gate failures fail-closed: no main-model call, no user reply, and an administrator alert; an allowed turn must produce a visible reply; silent messages remain in context. The blacklist/whitelist/graylist switch now covers both groups and QQ IDs, and private chat follows the same ordinary-message path when disabled; the three user-facing proactive-judge modes are removed. See the [changelog](CHANGELOG.md).

**2.11.26** adds explicit v2 handoff for image failures: 451/`content_safety` is classified as `policy_rejected` without five same-prompt retries; cancellation/reload persists a pending handoff and retries it on startup. See the [changelog](CHANGELOG.md).

**2.11.25** retries reasoning-only empty replies, adds a pre-gate total budget with vision timeout fail-open, and aggregates model-failure alerts by upstream and model. See the [changelog](CHANGELOG.md).

**2.11.24** adds a "session" line to model-failure alerts: group ID for groups and peer QQ for private chat, or `-` when unavailable. See the [changelog](CHANGELOG.md).

**2.11.23** adds pre-send content validation (`log` mode records only), receipt context, structured replies and validation timeout handling. See the [changelog](CHANGELOG.md).

**2.11.22** fixes the fragment pre-gate helper being registered as an event handler, which made every message log `missing 2 required positional arguments`; the three-argument internal call and pre-gate behavior are unchanged. See the [changelog](CHANGELOG.md).

**2.11.21** sends model-failure alerts to the administrator with four fields and a per-model/per-error-category 10-minute throttle that resets after a successful call; cron reply-health finalization now handles only the main agent, so sub-agent completion no longer ends the main turn. Also adds onboarding, pre-send content validation, owner-scoped turn watermarks, fragment pre-gate/message-count batching, and boundary-aware name matching; private chat is handled by LH by default. See the [changelog](CHANGELOG.md).

**2.11.20** restores the AstrBot 4.30 cron marker: `AgentWakeupEvent(source=cron)` now backfills `cron_job` before ordinary message handling, so scheduled images, reply health and emotion bridging no longer miss the marker. AstrBot 4.29 `CronMessageEvent` and existing `cron_job` values are preserved, and ordinary messages are untouched. See the [changelog](CHANGELOG.md).

**2.11.19** fixes group watermark supersede hitting explicit calls: ordinary group messages no longer cancel a pending @ or configured-name reply, while a new explicit call inside the window can still supersede it. Private-chat rules and defaults are unchanged. See the [changelog](CHANGELOG.md).

**2.11.17** supports AstrBot 4.29.1–4.30.2: the persona resolver adapts to both the four-argument/four-tuple and two-argument/three-tuple host signatures; native model and persona settings read both `agent_runner.config.*` and `agent.config.*`, and runtime detection accepts both `runner_type == "local"` and `runtime == "astrbot"`; outage replay passes `agent_runtimes` only on hosts that require it. See the [changelog](CHANGELOG.md).

**2.11.16** cleans up punctuation handling and retired technical names: event state keys now use `_livinghello_*`, cross-plugin reads keep one release of legacy-key dual-write, and the unused external scoring entry point is removed. Tests, UI examples and docs are aligned. Punctuation and naming changes are listed in the [changelog](CHANGELOG.md).

**2.11.15** maps QQ native face IDs to readable Chinese names, so a pure-face message becomes `[表情:微笑]` instead of `[表情:14]` for both judgment and the main model. It ships 294 common names, prefers a host face catalog when present, and keeps the numeric ID for unknown faces. Message flow and group behavior are unchanged. See the [changelog](CHANGELOG.md).

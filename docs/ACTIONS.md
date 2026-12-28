# Card actions

Each card on Today can be answered, finished, put off, declined or handed off in place. The app saves the decision and changes nothing else: it sends no message to a person, approves nothing, merges nothing and deploys nothing. There is one exception. An answer to a question from an agent or a goal is passed on to it.

| Action | What it takes | Effect |
|---|---|---|
| `answer` | `text`, optional `also` | Settles a question. Offered when the card asks for an answer or a decision |
| `done` | optional `note` | You dealt with it |
| `defer` | `until`, optional `note` | Comes back at that time |
| `not_mine` | optional `note` | You do not have this. Nobody is told |
| `hand_off` | `to`, optional `note`, `until` and `packet` | Someone else has it, and the review packet is saved as it was then. With `until`, the card comes back so you can check |
| `start_agent` | `goal`, optional `context` and `worker` | Starts a run that knows what the card and its project say. Needs a worker, see [agent runs](RUNS.md). Not offered while an agent works on the same thing, for a goal too, or until what one did has been read, which the card then says (`no_agent_yet`). Once it answered a review, another can [change the answer](INBOX.md#before-you-ask-a-reviewer-again) |
| `retry` | nothing | Sends a saved answer or agent request again after it was not accepted |
| `undo` | nothing | Takes the decision back, unless an agent already has it |

Deciding again replaces the last decision. Every decision stays in the history. Once an answer was passed on, or may have been, no other decision is possible until something changes: it could contradict what the agent has.

Today shows one row for each card, with the action most likely to be next. Open the row for the evidence and every other action. `j` and `k` move between rows, `a` takes the main action, `d` marks a card done and `l` puts it off. These letters act only while the keyboard's place is on a row, never inside an open card. Escape closes a form and keeps its words, and Ctrl or Cmd with Enter sends it. After a decision, a message in the corner offers to undo it.

What you type is kept in the browser tab until you send or cancel it, also when you switch between actions, decide something else about the card, reload, or open the review packet. If the card changes while you write, or you decide about it in another window, the page asks you to read it again before you can send. A press within a moment of a change does nothing, and nor does one just after the list moved under the pointer or the keyboard passed on to the next card. The Undo in the corner takes back only the decision that it names.

## What a decision covers

A decision covers one card with the evidence it had at that moment. The card moves to "Set aside" and stays there while that evidence stays the same, also after a restart. It returns to its place, with the old decision and what changed, when:

- You marked it done or handed it off, a week has passed, and it is about [someone who keeps your work waiting](INBOX.md#what-each-fact-becomes) and still does.
- Any evidence behind it is new or different. A new code revision is new evidence for an ask about code, and a failure that is fixed and comes back counts as new.
- The time you chose has come.
- You were waiting for someone and it has become your step. "Not mine" still holds then.
- An agent you started from it has ended. The card shows the result, and the run gets no second card. If you had already decided something else, the run keeps its own card, so a failure is never hidden.

A decision that has lapsed this way stays lapsed, even if the news goes away again. The app notices whenever it reads the cards, so news that comes and goes while the app is closed can be missed. One more limit: a signal in the hand-written file that is resolved and then reopened with the same content is still covered by the old decision. Change its text to bring it back.

These do not bring it back: the same facts read again, or a group that shrinks because one of its pull requests merged. While an agent started from the card is working, the card stays set aside even if the evidence changes.

Other cards are never affected. Handing off "Find another reviewer" clears only that ask. The fixes and approvals for the same work are cards of their own and stay open. An approval in a project is recorded only on the project page.

If another program is writing to the store, the app tries again by itself for a while. If that is not enough, it says whether your decision was saved. A saved one that was not passed on stays in Today with *Send again*, and sending it twice does no harm.

## One answer for every agent that waits for it

An agent often needs a decision that someone else has already asked you for. You answer once.

- **The agent names the decision.** A new agent is told which questions in its project wait for you. If it stops for one of them, it can say so. Your answer then goes to it by itself, whichever of the two you answer, on Today or on the Agents page, and also if it asks only after you decided. The form shows every agent that will get the answer. This holds only while the decision still has the words that the agent was told. A decision answers an agent once: if the agent names it again, it wants to know something more, so its question comes to you, with your earlier answer as a button.
- **It only reads alike.** The app compares the words and numbers of open questions, also between projects. It offers a match in the form, not ticked, with the agent's whole question. Nothing goes there unless you tick it. If you had already answered, the agent's card offers that answer as a button. An answer may not fit another project, so nothing passes between projects by itself, and an offer names the other project. The button for an answer from another project, or for one that is too long to show in full, only writes it into the field, so that you read it before you send it. At most five that read alike are offered, those of the same project first, then the newest.

The decision's card says what became of the answer: on its way, held up because the last check of the agent's machine failed, arrived, or not accepted. "Arrived" means that the agent was seen to go on after it got the answer. If two cards were answered differently at the same moment, or an agent still works with an answer from an earlier time that the decision was open, the card says so. If an agent did not accept it, its own card stays in "Needs you" and can send it again. Once an agent has the answer, or may have it, you cannot change or undo it on any of these cards.

Limits: an agent is told only about the questions that are open when it starts, at most 20, and never about notes from the signal file. An agent that asks after the decision's card has gone asks you again. A question from a goal has its own choices, so it is always answered by itself.

## Review packet

`/packet?card=ID` shows what the other person needs, as text to copy: the exact decision wanted, why the work exists, what changed, what did not, what must be true first, what happens after it merges, where it stands, and the evidence with its age. For a pull request, these come from the entry of the project's code stack that is linked to it. It lists what is not recorded instead of guessing. You can reword any section or fill a gap before handing it off. A packet leaves out your own reasons for passing the work on, such as a colleague's calendar. It never repeats a note from the signal file, so for such a card you write the request yourself.

The text is saved with the hand-off. If the facts change later, the page says so and still shows what you handed over.

## For other features

```python
app.actions.cards()     # inbox.cards(app) with decisions applied. Use this for "what needs the person"
app.actions.act(card_id, action, body, actor=None)     # returns {'card': the card now, or None if it is gone}
app.actions.packet(card_id)
```

Each card gains `actions` (what is possible now), `decision` (the one that stands, or `None`), `earlier` (one that no longer covers it, with `returned_because`) `runs` (agents started from it) and `inbox_lane` (where the inbox put it). `same_question` lists other open questions that are the same (`linked`) or read alike, and `answered_before` lists answers to questions that read alike. In both, `project` is the title of the other project, or `None` if it is the same one. `decision.shared` says where else the answer went. A card that was dealt with has the lane `set_aside`. Without a readable store every card is shown, with a warning.

`body` holds the fields above and:

- `request_id`: a new one for each press. Repeating it after a lost reply changes nothing and succeeds, even if the card has changed since.
- `evidence_key`: from the card that was shown. If the card has changed since, nothing is recorded.
- `decision`: the `key` of the standing decision, if there is one. If another window decided in the meantime, nothing is recorded.
- `origin`: optional, such as `chat`.
- `also`, for `answer`: `[{"card", "evidence_key"}]`, other cards to give the same answer, out of the card's `same_question`. If one of them has changed, nothing is recorded.

A refusal is an `HttpError` with a message for the person. Its `code` is `CARD_GONE`, `CARD_CHANGED`, `DECISION_CHANGED` or `NOT_DELIVERED`. The same calls are `POST /api/cards/{card}/{action}` and `GET /api/cards/{card}/packet`.

A card's text comes from outside sources. A program may propose an action, but only the person decides one.

### Receiving answers

A feature whose agents ask questions registers a receiver for its observation source:

```python
app.add_answer_receiver('goals', receive)     # receive(card, text, actor, key)
```

- It is called after the answer is saved, and never inside a store transaction.
- Raise `HttpError` with a status below 500 if the answer was not taken, for example because the question is no longer open. The answer then stays on the card in Today and can be sent again, changed or undone. After any other error the agent may have it, so it can only be sent again. It is never sent again by itself.
- The same `key` can arrive twice, because the app may stop between passing the answer on and noting that. The second time must change nothing and return normally, so look for the key before you refuse for any other reason. A refusal then also proves that no earlier try arrived.
- Give every new question a new `version` or `since`, or an old answer would cover it.
- An optional list of texts in the `choices` fact is shown as buttons.

Runs need no receiver of their own: `actions.py` passes their answers to `app.runs`.

## Storage

Decisions are `card.*` events in the stream `card:ID`: `answered`, `done`, `deferred`, `not_mine`, `handed_off`, `agent_requested`, `undone`, `lapsed`, `delivery_started`, `delivery_refused` and `delivered`. Each names the `card_id`, the `evidence_key` and, for a decision, the evidence it covered. The hand-off event holds the packet text.

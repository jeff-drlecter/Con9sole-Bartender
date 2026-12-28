# Game channel order

The reviewed list in `game_order.toml` projects into chat, voice, guides and official updates. A game uses its existing stable routing key. The sort name and displayed edition are separate. Changing only the edition does not rename, replace or move a channel. Update the revision when changing the list.

Promoted games come first, followed by frequent games. Promotion wins across lists. A duplicate within a group stops the preview. Remaining English names sort without leading emoji or case, including “The”, with the game key breaking ties. Remove a game from the groups and the games table to freeze its current slots. Add only reviewed, existing bindings. The current gaps are guides for HD2 and TFD and official updates for TFD. The legacy guide slots follow current guides in FC26, FC25, GTA V, 2K26 order.

## Local preview

Use Python 3.11 or 3.13 with the repository dependencies from the checkout root. Keep all inputs and outputs except the reviewed policy in a private directory outside the repository. Use the independently verified lounge ID from the existing deployment binding. Do not select it by name or first position.

```sh
python -m scripts.game_order baseline "$AUDIT_ZIP" "$PRIVATE/baseline.json" --lounge "$LOUNGE_ID"
python -m scripts.game_order update "$PRIVATE/baseline.json" "$PRIVATE" --lounge "$LOUNGE_ID"
```

The first command reduces an existing private permission export to the four categories and the active-room guard. It preserves raw overwrite masks without messages, topics, names or role lists. Protect the file as private data. The second command computes the per-ID preview and inverse together. It uses a content-addressed file in a private directory. An unchanged list and inventory reuse that file. Pass `--policy PATH` to review an alternative or use `preview` instead of `update` with an explicit new output file. Recheck the identity, type and category of each target before using a preview. Sync is derived from the child and parent overwrite sets.

These commands have no network or apply mode. Changes to the list are checked in the offline suite. There is no startup task, channel event listener or timer.

## Batch boundary

`features.game_order.execute` accepts a reviewed catalog, policy and original snapshot. No production writer is registered. Never trust a proposal as authority or use the fingerprint as a credential. A maintenance caller must retain the original and target, hold the exclusive maintenance window and independently verify current authorization for the exact direction and fingerprint. Use one persistent private journal directory for all attempts. The caller must supply the following operations.

* `inspect()` checks current authorization, voice and session idleness, routing and temporary-room bindings, channel management permissions, fresh full inventory and synchronized cache. Extract the same scope from both views and fail closed on any incomplete or stale evidence. Never synthesize a successful check from the baseline.
* `send_once(guild, rows)` issues one position batch, without transport retries, and returns True only on confirmed success. Each item contains only ID and position. No parent, permission or synchronization fields are allowed.

The batch reuses existing positions within each lane. It leaves platform channels and the first lounge slot fixed. If the lounge has drifted, stop and recheck the existing pinning mechanism. Partial writes, stale cache, cancellation and uncertain outcomes require separate reconciliation. Never replay a failed request. Restoring requires a confirmed application, separate authorization for the reverse direction and a fresh exact match to the whole target. After any change, verify representative member visibility and original post links separately. The audit does not establish either.

Run `PYTHONPATH=.:tests python -m unittest test_game_order` for the offline entry point and simulated batch checks.

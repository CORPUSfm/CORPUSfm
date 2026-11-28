---
title: Work — checkouts & waypoints
slug: work
order: 62
status: published
public: true
public_section: Concepts
---

# Work — checkouts & waypoints

**Work** (under **Development** in the sidebar) documents a piece of work against one or more
FileMaker files. A **checkout** starts from artifacts already in the catalog; each **check-in** adds a
**waypoint** that saves one Diff per file, which you can annotate with your own explanations.

A checkout is documentation, not a lock. It does not stop anyone changing the file.

## Starting a checkout

On the **Artifacts** page, select one or more comparable schema artifacts and choose
**Check out** — or open one artifact's details and choose **Check out** there. Each selected artifact becomes a **track** with its own sequence of versions. Add a
scope and a goal, then confirm.

- The set of tracks is fixed when the checkout starts.
- Two tracks can be versions of the same file. Each keeps the file's name and is told apart by its
  track number and the capture time of its opening artifact.
- The opening artifacts are **waypoint 0**, the baseline. No Diff is saved for it.
- Scope, Goal and explanations are saved exactly as you write them — every character, line breaks
  and surrounding spaces included. CORPUSfm sets no length limit of its own. You can edit Scope and
  Goal while the checkout is Open; that never changes tracks or recorded Diffs.

If a track's Job is configured to keep only its newest artifacts, the page says so. That is
information, not a requirement — your Job settings are never changed.

## Preparing a check-in

Choose **Check in** on the checkout. Every track must be accounted for in one of three ways:

- **Run its Job** — runs the track's known Job through the normal Queue. Requires the Automation
  permission.
- **Choose a stored artifact** — offer any stored artifact for that track. A different file name or
  file UUID is allowed.
- **Carry forward unchanged** — the track keeps its current artifact and records no changes.

No Diff starts until every track's artifact is available. A check-in waits for its Jobs and is
associated only with the exact runs it started. If a Job fails, the check-in stays pending: retry the
run from the Queue, or cancel the check-in. Cancelling never stops a Job that already started and
never deletes an artifact.

## Waypoints and recorded Diffs

When every track is ready, each track is compared with **its artifact at the previous waypoint**, and
the result is saved with the new waypoint. A waypoint is created even when nothing changed. Open a
waypoint from the checkout's timeline to see each track's comparison, its changed objects, and the
explanations.

A recorded Diff is kept exactly as it was at check-in. Re-ingesting, pruning or deleting the
artifacts later does not change or remove it, and it is never regenerated.

## Explanations

A waypoint page lists each track's recorded comparison (open the full saved Diff from there) and the
waypoint's explanations. Choose **Add explanation**, pick the recorded Diff when the waypoint has more
than one, select whole changed objects and write the explanation. One explanation can cover several
objects of the same Diff, and one object can appear in several explanations. Entries the Diff could not
align are hidden until you include them; switching between **By ID** and **By Name** or hiding entries
never drops what you selected, and **Selected only** lists every selected object so you can review or
remove it.

**Edit** opens the same dialog on that explanation's own Diff with its objects and text filled in.
Change either and choose **Update explanation**; Cancel leaves it as it was. If saving fails, your
draft stays open so you can try again. An explanation is the owner's account of a change, not proof of
who made it.

**Delete** on an explanation asks you to confirm first and deletes only that explanation — its waypoint
and saved Diffs stay. If the deletion fails, the explanation stays and you can try again.

While the checkout is Open, the owner can add, edit and delete explanations on **any** waypoint, even
when its source artifacts are no longer in the catalog.

## Missing sources

Each waypoint and each checkout shows whether the artifacts it refers to are still in the catalog. This
is checked every time the page loads; nothing is stored or changed by it.

- **✓ Available** — every referenced artifact is present.
- **⚠ Older source missing** — an earlier artifact is gone (for example, pruned by its Job). This is a
  warning only: the saved Diffs and explanations remain, and new check-ins can continue.
- **✕ Latest source missing** — a track's current artifact is gone. The next check-in is blocked,
  because there is nothing to compare against; the checkout header says which artifact is missing.
  The checkout stays Open and its history remains readable and editable.

A missing artifact is never reconstructed or silently replaced by another one.

## Closing and reopening

The owner can **Close** a checkout. A Closed checkout is read-only history: no check-in, Scope or
Goal edit, explanation change, or deletion until the owner **Reopens** it. A checkout is never closed
automatically.

## Deleting work

Only the owner can delete, and only while the checkout is Open and no check-in is in progress
(complete or cancel it first — deleting never cancels a Job).

- **Delete a waypoint** (the trash icon on a waypoint) deletes that waypoint **and every later
  waypoint**, with their saved Diffs and explanations. Earlier waypoints and the opening baseline stay.
  The next check-in continues from the latest remaining waypoint.
- **Delete a checkout** (the trash icon on the checkout) deletes its whole Work history: the opening
  record, tracks, waypoints, saved Diffs and explanations.

The confirmation names exactly what will be deleted, read from the server when you ask to delete, and
that confirmed range is recorded before anything is removed. If any waypoint, saved Diff or
explanation in it is added, removed or replaced before you confirm — for example by you in another
window, or by an assistant — the deletion is refused, nothing is deleted, and you are asked to start
the deletion again so you see the new set. Artifacts and Job runs are never deleted with Work. If a deletion is interrupted,
the confirmed waypoints are already out of the history; choose **Finish deleting** on the checkout to
complete the whole deletion you confirmed. Nothing else can be checked in or deleted until it finishes.

## Finding work

The **Work** page lists checkouts, Open first and then most recently updated, with each one's owner,
status and source state. Turn on **My work only** to see just yours. Search covers scope, goals,
explanations, file names and changed-object names; a result opens the checkout or the waypoint it
matched. Anyone with Library access can review and search everyone's checkouts; only the owner can
change them.

## Work through an AI assistant

A connected [MCP assistant](/docs/mcp) can do the same Work actions you can, as you: list and read
checkouts, create and edit your own, start and follow check-ins, read saved Diffs, write explanations,
close, reopen and delete. It uses your Library permission, and running a Job needs your Automation
permission, exactly as on this page. It cannot act as anyone else, and work it creates is yours.

A check-in started by an assistant, or from this page, finishes on the server: when its Job runs
land, the comparison is saved and the waypoint published without the page or the assistant staying
connected. If a run or the comparison fails, the check-in stays unfinished with the reason, for you to
examine. If an assistant loses the answer to a create or start, it checks Work before trying again.

An assistant reads long Scope, Goal and explanation text in pieces. Lists and summaries show it the
beginning of a long text, marked as an excerpt with its full length; it reads the whole text page by
page, and if you edit the text while it is reading, it is told to start again rather than combining two
versions. Long lists of selected or matched objects work the same way: a result that shows only part of
a list says how many entries it left out and how to read the whole list.

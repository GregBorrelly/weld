# Design decision: the living diagram

**Chosen by Greg on 16 Dec 2026**, from three concepts (editorial, living diagram, instrument panel). His words: "I like
this one, could it be made a little easier to read without giving away the wow factor?" A person's choice; a jury may
not overrule it.

**Build to:** `docs/design/concepts/living-diagram/readable.html` (preview: `readable-preview.jpg`). It is the
original concept (`index.html`) with a readability pass. Where the two differ, `readable.html` wins.

**Approved by Greg on 16 Dec 2026** after the readability, orientation, hierarchy and table changes below: "ok better, looks good".

## What must survive (the wow)

- The pipeline drawn as one line you can follow: backlog, plan, review, the build splitting into parallel builders,
  judge, merge, main. Features are tokens that move along it.
- Motion that means something: the station doing work breathes and its ring turns; a token flashes when its state
  changes; the status sentence and the "just now" line update as things happen.
- The paper-and-grid look, the large italic serif station names, the one signal colour for "happening now".
- The status as one plain sentence across the top.

## Readability rules (from Greg's request)

- No text on curves and nothing upside down. Notes on the arcs are straight, upright sentences.
- No label smaller than 11.5px; anything a person needs to read to understand the state is 13px or more and in the
  main ink colour, not the faint one. Monospace only for ids, clocks and small caps labels, not for sentences.
- Labels never overlap each other, a token or a line. When two would collide, move one; do not shrink it.
- The headline has its own full-width row and does not wrap at desktop widths.
- Feature names are shown in full, not cut to the first few words.
- No decoration that carries no information (the 01 to 05 step numbers were removed for this reason).

## The page says what it is (Greg, same day)

His words: "I don't immediately get what diagram am I looking at, is it a live diagram of the system, that's what the
user would expect." So, before the diagram and without hovering anything:

- A "Live" badge and one sentence saying what this is: the factory line as it is right now, work moving left to
  right from the backlog to main, each dot one feature of the item being built.
- A legend for the dot colours: being worked on, slow or waiting, passed, failed, not started.
- Someone who has never seen the page should be able to say what the picture is within five seconds. That is an
  acceptance check for the rebuild, tested by showing a fresh session only the first-screen screenshot and asking.

## The diagram leads; the rest is quieter (Greg, same day)

His words: his eye stays on the top, "which is good", but the bottom sections "compete a little visually", and the
grid background does not feel right all the way down, though he was not sure removing it was the answer.

- The grid is drafting paper for the diagram. It sits behind the diagram and fades out below it; the lower
  sections are on plain paper. (The supervisor's choice between keeping, removing and fading; Greg has seen it.)
- Below the diagram nothing is louder than the diagram: section headings are about 27px, not 38px; the spend
  figure is 40px, not 54px; cards have hairline borders and no fill, no heavy black outlines, no staggered stack.
- One strong colour on the page at a time: the live orange belongs to what is happening now.

## Two views of the same moment: diagram and table (Greg, same day)

His words: "we also need a table view of what's going on at the moment as well, aside from the diagram view."

- A Diagram / Table switch directly above the diagram. Diagram is the default; the choice is remembered per browser.
- The table lists what is going on now, one row per piece of work: every feature of the item being built (work,
  step, who has it, what it is doing right now, which try, time in this step, state), then anything else the
  factory is running outside the run (design, jury, exam), then what is waiting on the person.
- Same data, same colours and same words as the diagram; switching views never changes what is true, only how it
  is shown. The headline, the legend and everything below stay where they are.
- The table is the accessible and phone-width version of the diagram, so it must be complete on its own.

## The diagram must be true to the factory (Greg, same day)

His question on seeing one judge after two builders: "why not scale up the judges alongside the build?" The factory
already does: with parallel builders on, each feature is built and then judged in its own lane (its own worktree,
its own judge session), and only then are the lanes combined. The mock-up's single shared judge is the designer's
invention and is wrong. Where the mock-up and the real pipeline disagree, the real pipeline wins:

- Each parallel lane shows its own build and its own judge, so two lanes means two builders and two judges.
- After the lanes there is a combine step the mock-up does not show: each passed feature is merged onto the run's
  branch and the tests run again on the combination; a feature that does not combine goes back to be built again
  on top. Draw it, and draw that return path.
- The shape is drawn from the run's actual plan (how many features, which wait for which, how many lanes), not a
  fixed picture with two lanes.
- The number of lanes drawn is the number in use, and the diagram says so beside the ceiling ("2 lanes in use · up to
  30 at once"). A feature waits because it needs another feature's code, not because lanes ran out; say which.
- What many lanes look like is drawn in `docs/design/concepts/living-diagram/readable-30.html` (preview
  `readable-30-preview.jpg`): thirty thin lanes fanning out from the split through a build zone and a judge zone,
  one dot per feature coloured by state, counts in the line above. Build the many-lane state to that.
- It must stay readable with many lanes. Up to about six, draw each lane in full. Beyond that, draw the lanes
  compressed (thin tracks, a dot per feature, no per-lane labels) with a count, and let the table carry the detail.
  Never shrink text below the readability rules to fit more lanes.
- Acceptance check: for a real run, every station and every token position in the diagram can be matched to an
  event in that run's log.

## The memory is on the diagram (Greg, 16 Dec)

His words: "include addition of the memory module to the diagram, I need to be able to see it." Drawn in
`readable.html` (preview `readable-memory-preview.png`):

- A memory shelf runs along the bottom of the diagram, under the whole line: its count of remembered items, the
  newest one by title and time, and what was last read from it ("planner read 3 summaries").
- A green flowing arrow from merge down to the shelf ("summary written"), and arrows up from the shelf to the
  planner and to the builders ("read by the planner and the builders"). The arrows move only while memory is being
  written or read.
- Selecting the shelf opens the Memory view (recent items, summaries, drill-down to the exact change).

## Still to settle when it is built on live data

- What the diagram shows when nothing is running, when a run is paused for the usage limit, and when a job outside
  a run (design, jury, exam) is in progress.
- More than two parallel builders, and runs with eight or more features.
- Phone width: the line cannot simply shrink.

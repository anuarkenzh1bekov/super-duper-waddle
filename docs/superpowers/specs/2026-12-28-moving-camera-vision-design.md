# Computer vision for a moving camera: design, third version

Status: the user approved the first version on 2026-12-28 and then asked for a better one. On 2026-12-29 the user asked for one
more change: **the program finds the pitch by itself, and the coach can correct it if needed**. This version has that change; it
waits for approval. One thing the program cannot find out, so a person is asked once when a match is created: which kind of pitch
it is. Nothing in this document is built, and nothing was run on real footage. Numbers marked *simulated* come from the simulation
that section 13 describes.

It describes the whole graph in short and parts 0 and 1 in detail. Part 2 (ball and events) and part 3 get their own documents.

**What changed against the first version**

| First version | Now | Why |
|---|---|---|
| The coach marks points in up to three rounds, up to 6 pictures each. Without them the match does not go on | **The program finds the pitch by itself, and no run waits for a person.** The coach sees the drawn pitch and can correct it with a few clicks | The coach wants a result, not work. *Simulated*, usual conditions: the best answer was right in 37 of 48 matches |
| A wrong pitch looks like a right one | The program says whether it is sure. If it is not, the match is finished all the same, but the place of the pitch is marked as not confirmed, and no number and no answer of the agent uses it until a person says yes | *Simulated*, with bad lines, spectators and people on the next ground the best answer was wrong in 31 of 48 matches. How far "sure" can be trusted, on 288 matches that were not used to choose the rule: the program was sure in 153, and of these 141 were right, 11 off by 1 to 2 m, and one was wrong (2.5 m, camera 2 m high). This holds only if the kind of the pitch was entered right |
| Every view of the camera has its own mapping to the pitch (a homography) | One camera for the whole match: one place (a second one if it was moved), one lens, and for every picture a direction and a zoom | A homography per view needs marks to begin with, one camera can be found without them, and white lines in all pictures can pull on it. *Simulated*, two marked pictures, size of the pitch known: usual error 0.20 m instead of 0.61 m, and 0.2 % of the positions wrong by more than 3 m instead of 3.2 % (see section 13) |
| Nobody notices when a picture is tied to a wrong place of the background | Every moment is tied to two pictures, and the two must agree. Links between the kept pictures are checked by the pictures in between, and no single point can pull the camera away | A gap is better than a wrong position. *Simulated*: one wrong link among about 22 spoiled 15 of 16 matches without these rules and none with them |
| The size of the pitch is 105 x 68 m for every match (there is no way to enter it) | The program measures it together with the place. A person who knows it can enter it. **One question when a match is created: which kind of pitch is it**, full, for 13 and 14 years, 9 a side, or another one? | *Simulated*: length and width were both right within 1 m in 176 of 325 matches in which the program was sure of the place; 105 x 68 m would have been in 11. A youth pitch is a smaller copy of the full one, and pictures cannot tell them apart |
| An error is a number per moment | An error belongs to every position: near players are exact, far ones are not | One moment has both |
| No trusted moment: the run fails | The run goes on without positions and says why | A failed run explains nothing, and the video is useful without positions |

## 1. Goal and limits

Replace the placeholder stages with real ones for amateur matches filmed with **one camera that turns and zooms**. A camera that
does not move is the simple case of the same design. Football comes first, volleyball in part 3.

Given: offline processing, one graphics card with 12 GB, one developer, no labelled footage.

What stays: the engine (dispatcher, runner, cache, watchdog), the database as the place of the state, the scheme of the agent.

**Supported camera:** it stays in one place, on a tripod or in the hands of a person who does not walk, and turns and zooms. It
may be moved to another place on the same side of the pitch now and then, for example at half time. After a big move the program
looks for the new place by itself, after a small one the coach may have to say when it was (see `calibrate`; this was not
simulated). A sway of about 30 cm is part of the model, so a person may hold the camera. *Simulated*, two marked pictures: with a
real sway of 30 cm, 1.3 % of the positions are wrong by more than 3 m, with a slow drift of 1.5 m over the match 0.4 %, and with a
still camera 0.2 %. A camera that walks is not supported. Such moments should become gaps, but the program does not always see it:
from afar a slow walk looks like a turn.

**Not in part 1:** ball, possession, events, metrics, totals per player, detection of the halves, roles of players, volleyball, a
user interface.

### What was chosen and what was not

| Question | Chosen | Not chosen, and why |
|---|---|---|
| Where the pitch is in the picture | One camera model, fitted to the white lines and the common points of the pictures. The start comes from the centre circle, from the other lines, and from the people: how tall they are tells how high the camera stands | **Marks of the coach as the start** (second version of this design): work for a person in every match. They stay as the way to correct. **The lines alone**: worn and foreign lines fit a wrong pitch as well. *Simulated*, the best answer was right in 31 of 96 matches without the people and in 50 with them. **A homography per view**: see above. **A ready network for the lines**: all we found were trained on television pictures, none was measured on amateur footage, and PnLCalib and No-Bells-Just-Whistles are GPL-2.0. Part 0 tries one only if the search is not sure often enough. **An own network**: needs labelled pictures; it is part 3 |
| When the program is not sure of the pitch | The match is finished with the best answer, marked as not confirmed | **Waiting for the coach**: the match stands still, often for nothing. **Hiding the positions**: the coach has to click before seeing anything |
| When the pitch is searched | After `detect`, because the people are the only check that does not come from white lines: people who would be 2.6 m tall show that the circle of a small pitch was taken for the big one | **A stage of its own that looks for people in a few hundred pictures**: the answer would come about 20 minutes earlier, but nobody waits for it, and `positions` needs `detect` anyway |
| How large everything is | A person says which kind of pitch it is: the full one, the one for 13 and 14 years (82 x 50 m), the one for 9 a side (73 x 46 m), or another one. Each of the first three has its own table of measures, and the size within the kind is measured by the program. For another one there is no table, and the coach marks four points | **Always the full pitch**: the one for 13 and 14 years is nearly an exact smaller copy, its goals are smaller in the same proportion, and its players nearly so. It looks like a full one that is seen from nearer. *Simulated*, 24 matches on pitches for 13 and 14 years: a program that knew only the full pitch was sure in 15 of them and wrong in all 15, by 2.8 to 4.4 m. **The program finds out the kind**: *simulated*, with all three tables tried on every match, 9 of 24 full pitches were taken for one for 13 and 14 years, and in 3 of these 9 the program was sure. With a head start of 3 units for the full pitch the same happened the other way round: 9 of 24 pitches for 13 and 14 years were taken for a full one, and the program was sure in 3 of these 9. A person can be wrong as well (see section 8), but usually knows the pitch. |
| Which picture the detector sees | The original, reduced to at most 1920 x 1088 | The 720p copy: one pixel of it is 1.5 times larger on the pitch, and that is the main error of far players |
| Reading the video | Several stages read it, each for its own purpose | One stage for all: a change of one model would repeat everything |
| Data per picture | Files in the storage | Rows in Postgres: about 1.35 million boxes per match (10 pictures a second, 25 people, 90 minutes) |

## 2. The graph

```
probe                                            -> proxy, views, detect, (part 2: ball)
probe + views                                    -> camera
probe + views + detect (+ corrections, if any)   -> calibrate
probe + detect + camera                          -> track
camera + calibrate + track                       -> positions
track + positions                                -> teams
probe + positions + teams                        -> game_state
probe + teams + game_state                       -> events           (as today)
teams + game_state + events                      -> metrics          (as today)
probe + proxy + events + metrics                 -> clips            (as today)
probe + positions + teams + game_state + events  -> viewer_chunks
proxy + events + metrics + clips + viewer_chunks -> finalize         (as today)
```

| Stage | Queue | Reads the video | Change |
|---|---|---|---|
| `probe` | cpu | its header | real: size as shown, rate |
| `proxy` | cpu | yes | none |
| `views` | cpu | 1 picture in 2 s | **new**: a quick look, the pictures to keep, how they hang together |
| `detect` | **gpu** | 10 pictures a second | real: people and the colour of their shirts |
| `camera` | cpu | the same pictures | **new**: ties every moment to a picture of `views` |
| `calibrate` | cpu (was gpu) | no | real: finds the pitch, where the camera stands and where it looked, and says whether it is sure |
| `track` | cpu | no | real: paths of people in the picture |
| `positions` | cpu | no | **new**: paths in centimetres of the pitch, each position with its error |
| `teams` | cpu (was gpu) | no | real: only people on the pitch |
| `game_state` | cpu | no | real: shape of the teams, visible share of the pitch |
| `viewer_chunks` | cpu | no | real: the 2D scheme |
| `events`, `metrics`, `clips` | cpu | no | empty results until part 2 |
| `ball` | gpu | up to 30 a second | part 2, not in the graph before |

A stage may read only the files of the stages to the left of its arrow; a worker refuses any other read.

**Nothing in this graph waits for a person.** `calibrate` starts when `views` and `detect` have ended. It uses what the coach has
entered until then, and in most matches that is nothing. A correction that comes later is used by the next run, which repeats only
`calibrate`, `positions` and what follows them, never a stage that reads the video.

`worker-cpu` gets three processes instead of two: `proxy` and `camera` both work for long, and `calibrate` must not wait for them.
When several matches are processed at once this is not enough; then the long stages get a queue of their own.

## 3. Time and pictures

* **Base pictures.** `base_fps` is the smaller of the rate of the video and 30 (25 when the rate is unknown): the number that
  `proxy` gives to ffmpeg today. One function computes it for both. Base picture `n` is at `n * 1000 / base_fps` ms, the same
  moment as in the 720p copy.
* People are searched in the base pictures nearest to every 100 ms (`analysis_fps` is 10, as today). Each result carries the real
  `t_ms` of its picture, so nothing depends on the rate being a whole number.
* `probe` reads the header with one call of ffprobe and writes `probe.json`: `duration_ms` (from the check of the upload),
  `base_fps`, `width`, `height`. **The size is the one that is shown.** Today `core.video_asset` has 1920 x 1080 for a phone video
  that is shown as 1080 x 1920 (tried with ffmpeg); the check of the upload is corrected as well.
* `probe` does not walk through the packets. The check of the upload has looked at the end of the file, and `proxy` finds the real
  end when it converts. The other stages end with the last picture they get.
* `proxy` and its `timebase.json` stay as they are.

**The reader of pictures** (`af_pipeline/frames.py`) is the only way for a stage to open the video, besides `proxy`. It starts
ffmpeg with `SAFE_INPUT` and the same conversion to a constant rate as `proxy`, and gives `(t_ms, picture)`. It gets the address
from a callable `source_url(key, seconds)`, as `FfmpegProxy` does.

* The pictures come in a format whose header has the size (`yuv4mpegpipe`), so a wrong size in the database cannot shear them.
* `run_child` in `process.py` reads text by lines. It gets a variant for binary output with a **bounded** queue, because one 1080p
  picture is 6 MB and the reader is faster than the model. Cancel, time limit and killing of the group stay the same.
* A read that starts in the middle (after a failure) gives the same pictures with the same `t_ms` as a read from the start. This
  is a requirement with a test, because ffmpeg shifts the times after a jump.
* Every stage that reads the video has the fingerprint of the source in `external_inputs`, as `proxy` has. Otherwise a replaced
  video of the same length would get old results.

## 4. The stages of part 1

Files per picture are compressed numpy files (`.npz`, read with `allow_pickle=False`). Their fields and types are in
`af_contracts/vision.py`; a change of them is a new version of the stage. Summaries are JSON. `build_db_ops` reads only JSON: it
also runs in the scheduler. Coordinates in the picture are pixels of the shown original.

A **gap** is a time of more than 0.5 s in which it is not known where the camera looks. In a gap nobody has a position. A shorter
one is bridged: the paths of the people go on in a straight line. The camera itself is never interpolated, because a turn of half
a second would move everybody by metres.

Limits, fixed before part 0 and changed only by its report. They are constants of the stages, not settings of a run:

| Limit | Value |
|---|---|
| Two pictures are linked | at least 40 common points after RANSAC, median error up to 3 px at 1080p, in at least 5 of 9 parts of the picture, zoom differs up to 2.6 times |
| A witness agrees with a link between two kept pictures | the way over it ends where the direct way ends, within 2 % of the width of the picture (median of the common points) |
| Pictures kept by `views` | up to 24 |
| Usual distance of the background | one unknown of the match, starts at 125 m |
| Fast turn, the moment is not used | the picture moves by more than a quarter of its width in a second |
| Sway of the camera around its place, for every picture on its own | about 30 cm; more than 1 m is not plausible |
| Plausible camera | 0.5 to 40 m high, lens term within 0.25, roll within 11 degrees, view 12 to 108 degrees wide |
| Full pull of a mark or a common point on the fit | up to 3 times its usual error; beyond that a mark keeps the same pull (Huber), and a common point loses it (Huber first, then Cauchy) |
| Size of the pitch | full: 86 to 124 m long and 43 to 91 m wide, usually about 101 x 65 m; for 13 and 14 years: 75 to 108 m by 38 to 80 m, usually about 82 x 50 m; 9 a side: 56 to 81 m by 28 to 60 m, usually about 73 x 46 m. An entered size holds within about 0.7 m; a place with another size costs up to 12 units |
| A line of the pitch can be judged | where it is at least 1 px thick in the picture |
| Height of a person, the median over the match | on a full pitch 1.71 m; a larger one costs much, a smaller one little, because children play there as well. On a pitch for 13 and 14 years 1.55 m, for 9 a side 1.42 m |
| Another place of the pitch | it puts the same pixels more than 1 m away (median, measured from the middle of the pitch) |
| **The program is sure of the pitch** | white lies on at least 14 of 16 equal parts of the centre circle (a part counts when any kept picture has a white point there, at most 4 px from the drawn circle and with its direction), every other place is at least 2 units worse (see the score in `calibrate`), the people are at most 12 % taller than usual (on the two smaller kinds of pitches also at most 12 % smaller), and a person has said which kind of pitch it is |
| A mark is left out | more than 9 px off after the fit, at 1080p; the worst one goes first, then the fit is repeated |
| A white line is looked for | within 12 px of the drawn one at first and 4 px at the end, at 1080p |
| A position is used | predicted error up to 4 m (see `positions`) |
| A track goes on after an interruption | up to 2 s |

### views
* Takes one picture in 2 seconds, always one in which `detect` looks for people as well, finds points of the background on it
  (reduced to 720 lines) and compares it with the pictures kept so far. A picture that cannot be linked to any of them is kept
  too. **Then more pictures are kept until 98 % of all pictures looked at are linked to two kept ones**, because later every
  moment needs two. It stops at 24 pictures in any case, and the warning `filming_not_linked` then says how much of the match is
  left without two links. People are not masked: they are few and move differently, so RANSAC drops them.
* Links the kept pictures with each other and stores the common points. **Every such link needs witnesses:** other pictures looked
  at that are linked to both of its ends. The way over a witness must end where the direct way ends. A link that most of its
  witnesses contradict is dropped, one with fewer than three witnesses is not trusted, and a picture without a trusted link counts
  as not linked. *Simulated*, one or two wrong links in a match: all 48 were found, and none of the 648 good ones was lost. When
  all links of one kept picture led to the same wrong place, but not those of the witnesses, this picture was cut off in all 16
  matches; without the check none of them got a solution.
* Chooses about 6 of them for the page. Later the found pitch is drawn on these first. They are sharp, the widest first, spread
  over the directions of the camera **and over the time**, one from the first and one from the last third of the match. Otherwise
  nobody would notice that the camera was moved. The coach may open any other kept picture as well. A group of pictures that is
  not linked with the others gets a picture of its own if it is more than a tenth of the match.
* Says early what is wrong with the filming, as warnings of the run, which are visible at once: too few links
  (`filming_not_linked`), blurred or dark (`filming_unclear`), too close (`filming_too_close`).
* Output: `views.json` (time, share of the match, links), `links.npz`, `seen.npz` (for every picture looked at, its mapping to the
  kept picture next to it), `key_NNNN.jpg` in full size. The pictures show people. They are kept and deleted as all files of a
  run: with the match, or 30 days after a run was stopped (`failed_run_files_keep_days`).

### calibrate
**It finds the pitch without help.** What a person has entered is one more thing that the answer must explain, and never a
condition for the start.

* Input: `views`, the boxes of `detect` on the pictures that `views` has looked at, and the corrections of the match, if there are
  any. For every picture its last saved marks count, and only for the video on which they were made. If a new version of `views`
  does not keep a marked picture any more, its marks are not used and are named.

**The search**
1. *Turn and zoom* of all kept pictures follow from the links alone. The links hardly tell the lens, so four lenses are tried.
2. *White lines.* On the kept pictures, points that are brighter than what lies on both sides of them at the width of a line, with
   grass around, and the direction of the line there. All pictures together vote for the direction of the pitch. *Simulated*: one
   of the best three directions was right within 0.4 degrees in 46 of 48 matches.
3. *The centre circle.* Seen from above, a circle with the radius of the kind (9.15 m on a full pitch) is looked for among the
   white points. It gives the middle of the pitch and the height of the camera at once, and straight lines cannot imitate it. The
   arc in front of a penalty area has the same radius, but it is less than a third of a circle. *Simulated*, 48 matches with such
   arcs, of which the program did not know: right in 30 instead of 32, sure in 26 as before, and never wrong by 2 m or more when
   it was sure. *Simulated*: found in all 34 of 48 matches in which it was white and in sight, with its middle within 0.7 m.
4. *The people* are the second way, for a circle that is worn or out of sight. How tall they are in the picture tells how high the
   camera stands, and where they are tells roughly where the game is.
5. *Places.* Around the circles and around the game, the ends and the sides of the pitch are tried where many white points of
   parallel lines meet, by the fixed measures (on a full pitch 5.5, 16.5, 9.15 and 40.32 m), and at usual sizes. This is done for
   up to three directions of the pitch, each time along and across. Every time the best 40 of a few hundred places get a short
   fit.
6. *Full fit* of the best three that are really different places. Then the search is repeated once with the exact direction and
   lens of the best one, and other places that are nearly as good (within 6 units) get the full fit as well, 11 at most. In the
   simulation all this took about 19 seconds a match on one core; real pictures have more white points.

**The kind of the pitch is told, not found.** The measures of the lines are a table in the sport plugin, one for each kind: `full`
(Law 1; in England from 15 years on), `u14` for 13 and 14 years (circle 8 m, penalty area 13 x 32 m) and `nine` for 9 a side
(circle 6 m, penalty area 12 x 29 m), the last two as in the [guide of the English
FA](https://thefa.com/-/media/cfa/cheshirefa/files/facilities/pitch-size-metric.ashx). The steps above are the same for all of
them. *Simulated*, 24 usual matches on each kind, the kind entered: the place was right in 18 (`full`), 21 (`u14`) and 21 (`nine`)
of them, and the program was sure in 17 of each. Of these 51 one was off by 1 to 2 m, none by more.
* If nobody has entered the kind, the full pitch is searched, and the state is `unsure` with the warning `pitch_kind_unknown`: the
  scheme is there, but no number is used until somebody enters the kind. This starts a run that repeats only `calibrate` and what
  follows.
* The number of players does not tell the kind: people also play 7 a side on a full pitch.
* Other countries have other measures. A new kind is one more table.

**The score** of a place is the sum of four parts. Each is a logarithm of a probability, so one unit is a factor of 2.7:
* *Lines.* For every line of the drawn pitch: does white lie where the line should be seen? All pictures vote together for each
  line. A line without white costs little, because lines are worn. White that goes on past the end of a line, 1 to 7 m, counts
  against it. This is how foreign lines give themselves away.
* *Height of the people*, see the limits.
* *The game.* Only gross contradictions count: many people more than 4 m outside, or a strip inside the pitch that stays empty
  although it was in sight. Spectators stand next to the lines, and on the next ground others train, so this part may cost little.
* *What is usual:* the size, and a camera a few metres behind the touch line and not far from the middle.

**The fit**
* **Everything is fitted together:** one place of the camera with a small sway, one term for the lens, the size of the pitch, and
  for every kept picture direction, tilt, roll and zoom. What it must explain: the white points next to the drawn lines, the
  common points between pictures, and the marks of the coach if there are any. A common point inside the drawn pitch counts as a
  point of the ground, every other one as a point of the background. The people are used only by the score, not by the fit: their
  height is too rough for it.
* **The lens term acts up to the corners of the picture and stays constant farther out.** Otherwise it folds places far outside
  the view back into the picture, and there they look like visible ones. Our own simulation had this error at first.
* **How far away the background is, is one more unknown of the match.** When a camera sways by 30 cm, a fence 50 m away moves by
  10 px in the picture, and by more when it is zoomed in. A fit that takes the background for endlessly far away mistakes this for
  a turn. Single points are nearer or farther than the usual distance; this counts as error, but only in the direction in which
  the sway moves them. *Simulated*, two marked pictures, camera in the hands: 1.3 % of the positions were wrong by more than 3 m,
  and 4.1 % without this unknown; from the marks alone 1.2 % and 38.8 %. With a fence 3 to 12 m behind the pitch it was 2.2 %,
  with a background 150 to 400 m behind it 0.7 %.
* **No single point decides:** the pull of every mark, every white point and every common point is limited (see the limits).
  *Simulated*, two marked pictures: without this rule and without the witnesses one wrong link was enough, and 15 of 16 matches
  got no solution. With this rule but without the witnesses it was 8 of 16, with both none.
* The pitch looks the same from both sides, and nothing in the picture tells them apart. So the touch line next to the camera is
  always `y = 0`, and the end on the left, seen from the camera, is `x = 0`.

**Is it sure?** Every answer has a state:

| State | When | What follows |
|---|---|---|
| `sure` | The kind of the pitch is known, the centre circle lies on white all around, and no other place is nearly as good (see the limits). A full pitch entered as one for 13 and 14 years, or the other way round, is not noticed (see section 8) | Everything goes on as usual |
| `unsure` | There is an answer, but one of these is missing | The match is finished with it, marked as not confirmed |
| `none` | No plausible place was found | The match is finished without positions; the reason is a warning |

* *Simulated*, 576 matches under 12 conditions, all on full pitches and with the kind known: it was sure in 325. Of these 305 were
  right, 19 off by 1 to 2 m, and one was wrong (2.5 m, camera 2 m high). The rule was chosen on one half of the matches; section
  13 has the other half on its own. **The circle is the best sign for the place:** worn and foreign lines are straight, and the
  arc in front of a penalty area is less than a third of a circle. It does not tell the kind of the pitch. In the 397 matches in
  which the circle was painted the program was sure in 325. In the 179 with a circle worn away it never was, although its best
  answer was right in 55 of them.
* Choosing among the next best answers was tried and left out: when the program was not sure and its best answer was not right,
  the right one was among the next three in only 65 of 175 cases. A click helps more.
* **A camera that was moved.** Kept pictures that are not linked to each other form groups, and every group with more than a tenth
  of the match is searched on its own. So a camera that was carried away at half time gets a second place without help. The size
  of the pitch and the lens are common to all groups. A small move does not break the links: from afar a step to the side looks
  almost like a turn. Therefore the first and the last third of the match are also scored alone. If each of them fits another
  place better than the common one by 5 units or more, the state is `unsure` with the warning `camera_moved`, and the coach says
  when it was (`camera_moved_ms`). Then the pictures before and after this moment are two groups, and links between them are not
  used. A match with several groups has the worst state among them; a group without a pitch has no positions. None of this was
  simulated.
* **Pitches without a table** (5 and 7 a side, indoor) have the kind `other`. There is nothing to search for: the state is `none`,
  and the match is finished without positions. If the coach marks four points and enters the size (from 25 x 15 m), the next run
  takes the place from them. Its state is `unsure` until a person says yes.

**The size is a question of its own.** The place can be right, measured from the centre circle, while an end line is missed by
several metres: from a low camera the end lines are thinner than a pixel. So `sure` is about the place and does not promise exact
ends. *Simulated*, matches in which the program was sure: the length was right within 1 m in 68 % and off by more than 3 m in 22
%, the width in 73 % and 16 %. An entered size removes this error almost completely (48 matches): measured from a corner 1 % of
the places were wrong by more than 3 m instead of 24 %, and the program was sure in 29 matches instead of 26.

**When the coach corrects.** Marks are named points in a picture: a click on the point, and its place on the plan. They add places
to the search, count in the score, and pull in the fit.
* *Simulated*, 60 matches under six conditions in which the best answer was off by 1 m or more. The coach clicks the point that is
  off the most, with 2 px of error, and looks at the new drawing: after one click 40 of them were right, and 57 after up to four
  clicks; three stayed wrong.
* A mark that contradicts the others is left out and named by its picture and its point, and the stage goes on. *Simulated*, two
  marked pictures with one wrong mark: all 32 were found, and no right one was left out.
* **Marks do not confirm the pitch, eyes do.** The rule for `sure` stays the same. Marks make it easier to reach, because places
  that contradict them fall behind. If the state is still `unsure`, the coach looks at the new drawing and says yes. If more than
  a quarter of the marks had to be left out, it is `unsure` with the warning `marks_do_not_fit`.

* Output: `calibration.json` (state, camera, pictures, their uncertainty, size, marks left out) and `overlay.json` (for every kept
  picture the lines of the pitch in pixels, and how much of them lies on white). Warnings of the run: `pitch_not_confirmed`,
  `pitch_not_found`, `pitch_kind_unknown`, `camera_moved`, `marks_do_not_fit`, `pitch_size_differs`.

### camera
* For every analysed picture: the common points with the best two pictures of `views` (those with a trusted link first), directly
  and without a chain of neighbours. So errors do not add up over time. About 80 pairs per picture as 16-bit numbers, about 35 MB
  per match before compression.
* The pairs are stored and not a homography, because the lens is known only after `calibrate`.
* Pictures of a fast turn get no common points, because the shutter of a phone reads line after line and shears them. The motion
  below is still given.
* The motion from the previous picture as a homography, for `track`.
* Runs beside `detect` and does not need the boxes.

### detect
* A general detector with ready weights, class "person" only. First candidate: the D-FINE weights that were trained on COCO alone,
  Apache-2.0 (its authors warn that the ones trained on Objects365 may not be free for commercial use). Second: RF-DETR in the
  sizes N to L, Apache-2.0; what they were trained on is checked before the download. Ultralytics is not used (AGPL-3.0). No
  training in part 1.
* The size of the input is chosen in part 0. Speed does not decide it: a detector with 31 million parameters and random weights
  did 39 pictures of 1920 x 1088 a second on this card with 2.4 GiB, that is 23 minutes for a match.
* Per box: corners, score, and a description of the shirt as 24 numbers of one byte (a histogram of colour of the upper half of
  the body). No classes for goalkeeper and referee.
* Pieces are checkpoints and rows of `stage_chunk` as today. When the memory of the card is not enough, `ResourceExhausted` is
  raised, and the next attempt takes half the batch.

### track
* Works in the picture, with the motion of the camera removed, so it does not wait for `calibrate`. Matching in two steps, first
  the sure boxes and then the weak ones, as in ByteTrack (MIT).
* `feet_seen`: the lower edge of the box is inside the picture, and its middle is not in the box of a person who stands nearer,
  that is, whose box ends lower.
* Joins an interruption of at most 2 seconds by place and colour of the shirt. During the interruption the person has no position.
  Where the motion from the previous picture is unknown, all tracks end.
* **A person who leaves the picture and comes back later is a new track.** The colour of a shirt cannot tell team mates apart. So
  there are no totals per player for a match until a model of appearance is added.
* Output: `tracks.npz` (track, `t_ms`, box, `feet_seen`) and `tracks.json` (first and last moment, number of pictures, mean score,
  mean shirt over the sure boxes).

### positions
* Finds direction, zoom and sway of the camera for every analysed picture from the pairs of `camera` and the result of
  `calibrate`. Where this is not possible, the moment has a reason: `no_link`, `one_link`, `links_disagree`, `fast_turn`, or
  `no_pitch` when no pitch was found, for the whole match or for one group of pictures.
* **The two links check each other.** If the directions of the camera that follow from them differ by more than three times their
  uncertainty, the moment is not used. A wrong link, for example to a fence whose posts all look the same, would otherwise move
  all players and nobody would notice. *Simulated*, a fifth of the moments tied to a wrong place: 19 % of the positions were wrong
  by more than 3 m without this check and 0.9 % with it. It cost 0.3 % of the moments of a match without wrong links. A moment
  with only one link must agree with a checked moment at most 1 s away, carried over by the motion that `camera` has measured,
  otherwise it is not used either (this was not simulated).
* Feet are the middle of the lower edge of the box. Without `feet_seen` there is no position.
* Centimetres of the pitch, smoothed within a track, never across a gap. The size of the pitch that was used is in the output, and
  the later stages take it from there.
* **Every position has a predicted error:** the distance that should hold the true place in 90 % of the cases, `sqrt((2.15 * s)^2
  + (1.65 * 3 * m)^2)`. Here `s` is the uncertainty of the fit at this place (one standard deviation, times a factor from part 0),
  `m` is how many metres one pixel is there, and 3 px is the error of the feet. The feet count in one direction only, away from
  the camera, hence 1.65 and not 2.15. *Simulated*, two marked pictures: 89 to 90 % of the positions were inside, also with bad
  lines or with a camera held in the hands, but only 79 % (75 % with bad lines) when a wrong size was not noticed. It says nothing
  about a pitch that was found in a wrong place; this is what the state of `calibrate` is for. A position over the limit is
  dropped. The number is for the program only. It is not shown and not used in answers of the agent until part 0 has compared it
  with real errors.
* The visible part of the pitch as a polygon, cut at the horizon.
* One row of `calibration_segment` per stretch without a gap. Today `calibrate` writes this table.

### teams
* Only tracks that are on the pitch (2 m of tolerance) for at least half of their positions. Spectators, coaches and substitutes
  stay out of the database.
* Two groups by the mean shirt of a track, started from the two kit colours if both are understood. A track whose distance to both
  groups is more than three times the usual one is a goalkeeper if it fits `gk_kit_color`, otherwise `other`.
* **Which group is team A** comes from `core.match_team.kit_color`. That is free text: `#rrggbb` and the usual names of colours in
  English, Russian and Kazakh are understood. If it is empty or not understood, or both teams fit the same group, the order is
  arbitrary and the run has the warning `team_sides_unknown`.
* The colours are in `external_inputs`. `position_role` stays empty.

### game_state
* Team state every second. The centre needs 60 % of the players of the team, rounded up (7 of 11). Width, depth and area need 80
  %, rounded up (9 of 11), because every missing player makes them smaller. Otherwise they are empty. `n_tracked` is the number
  that is seen. The number of players per side is a setting of the match, because amateurs also play 7 or 9 a side; it is in the
  key of this stage.
* `visible_share`: the part of the area of the pitch that is in the picture.
* Empty in part 1, because it cannot be known: possession, phases, the line of defence (needs the direction of attack) and the
  periods. The coach sets the periods as today (`PUT /matches/{id}/periods`).

### viewer_chunks
The format stays: pieces of 30 s with `[t_ms, [[track, x, y], ...]]`. Two additions: the visible part of the pitch, and `null`
instead of the list in a gap. An empty list means that the camera is known, but nobody has a position.

### events, metrics, clips
They write empty lists, not invented data. They stay marked `synthetic`, and so does every run of part 1: without the flag the
agent could answer "no shots" about a match in which nobody looked for shots. Today the agent says about such a run that its data
is made up. The sentence becomes: "Events and numbers of this match do not come from the video yet, so they do not show what
happened on the field". That is right for empty and for invented data. `finalize` has no invented data and becomes an ordinary
stage.

## 5. Database and API

One migration:
* `stage_run.stage` allows `views`, `camera` and `positions`, and `stage_run.external` keeps the outside inputs of a stage (see
  "Corrections"). **Runs that are not over are cancelled:** they lack the rows of the new stages, and their files have the old
  form. A new run is started by hand; today there are only runs with placeholders.
* `core.manual_calibration`: one row per picture as today, plus the video it belongs to.
* `core.match`: `pitch_kind` (`full`, `u14`, `nine`, `other`; empty: nobody has said it), `pitch_source` (`default`: nobody has
  entered a size, the program measures it; or `entered`), `players_per_side` (empty: 9 on `nine`, 7 on `other`, otherwise 11) and
  `camera_moved_ms`.
* `core.pitch_check`: what a person said about a found pitch: the match, the run, the result of its `calibrate` (`output_hash`),
  `right` or `wrong`, who and when. **It belongs to the result, not to the run.** A later run that finds the same, for example
  from the cache, has the answer as well. For this `calibrate` uses fixed random numbers and writes rounded results, so that the
  same input gives the same `output_hash`. A run that finds something else has to be looked at again. The latest answer counts.
* `calibration_segment` loses `h_matrix`; `source` and the error stay. The placeholder that writes it moves to `positions` in the
  same commit.
* `team_state.visible_share`, also in `read.team_state`.
* `perception.run`: `pitch_state` (the state from `calibrate`), `pitch_kind`, `pitch_length_cm` and `pitch_width_cm` (what the run
  used). `calibrate` writes them in `build_db_ops`, so a result from the cache brings them as well.
* `perception.view_picture`: run, `t_ms` and file of every kept picture, written by `views` in the same way. The API needs the
  list and does not read files.
* Every new table and view gets its rights in the same migration, because the old ones cover only what existed then. `api_rw` may
  read `core.pitch_check` and add to it.

**Not confirmed means not used.** `read.match_context` gets the field `pitch`: `confirmed` or `wrong` when a person has said so
about the pitch of the shown run, otherwise the state of the run. A run with placeholders has no state at all (the field is
empty), and nothing changes for it. **The rule is in the database and not in each caller:** `read.team_state`, from which the
agent reads, has no rows when `pitch` is `unsure`, `none` or `wrong`. An answer of the agent that needs them has the warning
`pitch_not_confirmed`, because an empty answer would look as if nobody had been there. The scheme with the players is still shown,
but only together with the label: `GET /matches/{id}/media` gives the addresses of the scheme and `pitch` in one answer, also to
guests who have a link. It never gives the pictures of `views`. `GET /matches/{id}` has `pitch` too, so a client can ask the coach
to look at the match.

`POST /runs/{id}/pitch-check` with `{"right": true}` is "yes, this is the pitch". It is accepted only when the kind has been
entered and the run used this kind, because nobody can see a wrong kind in the drawing. It repeats no stage, so the numbers are
there at once. `{"right": false}` takes away also a pitch of which the program was sure. Both change only the label and never
which run is shown.

**After a correction the new run is shown.** Today the first run of a match becomes the shown one when it ends, and a later one
only by hand (`perception.activate_run`). Now a later one does it too when it uses a new correction or a newly entered kind or
size, whatever its state: a person has said that the old pitch is not right. The request marks the run for this
(`perception.run.show_at_end`). A run that failed or was cancelled is never shown, as today, and no run replaces one that was
created after it (`created_at`, taken from the clock when the request has the lock of the match).

**Kind and size of the pitch.** `POST /matches` accepts `pitch: {kind, length_cm, width_cm}` and `players_per_side`; `PUT
/matches/{id}/pitch` sets the pitch later. All of it may be missing, so that nothing stops, but a form for creating a match should
always ask for the kind, with nothing chosen beforehand, because a wrong kind may not be noticed later. The program measures a
missing size. An entered size outside the limits of the entered kind is refused, because one of the two is wrong. **The size
belongs to the run that used it:** `calibrate` writes it to the run, and the agent (`read.match_context`), the corrections and the
view of events take it from there. A run without a size (placeholders, or no pitch found) has no real places either; for it the
size of the match counts, as today. So the size can be corrected at any time, a run that is already shown stays right in itself,
and the next run uses the new size. The size that the program has measured is never written to the match. If the lines contradict
an entered size so much that a place with another one is still better (see the limits), the run uses its own and has the warning
`pitch_size_differs` with both. Every stage that reads the size or the number of players from the match, real or placeholder, has
it in its key, because both can change now.

**Corrections.** `POST /matches/{id}/calibration`:
```json
{"pictures": [{"t_ms": 61200, "points": [{"image": [812.0, 440.5], "name": "centre"}]}],
 "camera_moved_ms": [2760000]}
```
* 0 to 12 points per picture. Zero points take a picture back.
* **A point has a name and no centimetres** (today it has centimetres): its place follows from the size of the pitch, which may
  still change. The sport plugin gets a table of the named points and lines, and `calibrate` has the version of the plugin in its
  key (`uses_plugin`). On a pitch of the kind `other` only the corners, the ends of the halfway line and the centre are offered.
* Accepted as soon as a run of the match has finished `views`; `t_ms` must be one of its pictures (`perception.view_picture`).
  Before that the answer is `no_input_expected`, as today.
* **Every correction gets a run that uses it, and the answer names it:** one whose `calibrate` is not in the queue yet, otherwise
  a new one that the request starts itself. The new one takes everything up to `camera` and `track` from the cache. (Today marks
  for which no run waits are refused and lost.) A kind or a size that is entered later (`PUT /matches/{id}/pitch`) works in the
  same way; as long as the match has no video, it is only saved. Both requests take an `Idempotency-Key`, as `POST
  /matches/{id}/runs` does, so a repeated one starts nothing. If too many runs of the match are not over yet, the request is
  refused like any other new run, and nothing is saved. The corrections belong to the match: if a run fails or is cancelled, the
  next one uses them.
* The key of `calibrate` contains the latest marks of **every** picture, the kind of the pitch, the size with `pitch_source`, and
  `camera_moved_ms`. Today it is only the last row of the match.
* **What is in the key is what is used.** The dispatcher writes the marks, the kind, the size, the number of players and
  `camera_moved_ms` to `stage_run.external` together with the key, and the runner hands this copy to the stage. Otherwise a change
  that comes while the stage waits for a worker would be saved under the old key. Both this and the two requests take the strong
  lock of the match, so the answer is right: the requests with `matches.lock_for_write` (the one for marks does not do it today),
  the pass of the dispatcher with `core.lock_match(id, true)` from its start when `calibrate` may be queued (today it takes the
  weaker one, `hold_match`).
* No real stage waits for a person. The state `waiting_for_input` stays in the engine, and the placeholder `calibrate` still waits
  when a run asks for it (`mock.calibration` is `needs_input`), so that this state stays tested. A request that finds such a run
  lets it go on, as today.
* The old body goes away. No client in this repository uses it; the tests that send it (`test_api.py`, `test_api_failures.py`,
  `test_api_repeats.py`) move to the new one. The tests that know the old graph or put marks into the table themselves change as
  well: `test_dag.py`, `test_engine.py`, `test_engine_failures.py`.

`GET /matches/{id}/calibration` returns the pictures with their addresses, the marks, and the newest fit: its run, its state and
the addresses of `calibration.json` and `overlay.json`. It also says whether the shown run lacks a correction, for example because
the run with it failed; the page then offers to start it again. Only the admin may use these requests, because the pictures show
people.

**The page for looking and correcting.** Nobody has to open it. There is no user interface in this repository, so part 1 has one
static page for the developer. The names and places of the points come from the sport plugin.
1. It shows the found pitch, drawn on the pictures that `views` has chosen for it, and then on those whose drawn lines lie on
   white the least. Next to it stand the kind and the size in words ("for 13 and 14 years, 82 x 50 m"). If the kind is not known,
   the page asks for it first. It also shows the place of the camera on the plan: the coach knows where it stood. A magnifier
   helps: far away one pixel is up to a metre.
2. "Yes, this is the pitch" can be pressed after four pictures in different directions have been looked at. On a single one an
   error of 1 or 2 m is easily missed, and a "yes" to a wrong pitch would bring wrong numbers.
3. If the drawing is off: click a point on the picture, then its place on the plan. If the kind is wrong, choose another one; if
   the size is known, enter it. If the camera was moved, enter when.
4. The new run starts with the correction (see above), so the page may be closed. It shows the new drawing as soon as `calibrate`
   is done. The coach says yes or clicks once more. After the yes there is nothing left to do.

The real screen for the coach is a task of the frontend.

## 6. Models and deployment

* `models.lock.json` in the repository: name, file, sha256, licence of the code, licence of the weights, the data they were
  trained on, source. `StageImpl.weights` holds names from it. The scheduler takes the hashes for the cache key from this file and
  needs no weights; today it hashes the files themselves.
* The worker checks a file against the lock when it loads it. A missing or different file is a `PermanentStageError`: a retry
  cannot help.
* Weights are fetched by a person with `scripts/fetch_models.py` into a folder outside git, mounted read-only. Workers have no
  internet, and that stays.
* The shared image gets numpy, scipy and opencv (headless). A second image on top of it adds torch with CUDA, for `worker-gpu`
  only. Stage modules import torch inside `execute`, because the scheduler loads all stages.
* `docker-compose.gpu.yml` adds that image, the card, shared memory and a higher memory limit. The basic file works without a
  card, as CI needs it.
* `AF_MOCK_STAGES=false` switches to the real set (today it ends with an error). **A deployed service does not mix real and
  placeholder stages**, except `proxy` as today; until plan D is finished, tests and development combine the finished ones with
  placeholders. CI and development without a card keep the placeholders, which get the three new stages too: each writes the JSON
  summary of its real stage with made-up content, and the one of `positions` the rows of `calibration_segment`. The placeholder
  `game_state` stops reading `calibration.json`: `calibrate` is not among its inputs any more, and a worker refuses such a read.
* Every stage whose output changes gets a new version, in the same commit.

## 7. Part 0: the check on real clips

It comes first and changes nothing in the project. Its question: **does the program find the pitch of a real match by itself, does
it know when it does not, and are the positions good enough then?** Scripts and clips are in a folder outside the repository. The
geometry is written as plain functions without a database, so that part 1 can take it over. Only the report comes here,
`docs/experiments/<date>-camera-check.md`, with numbers and without pictures of people.

**Needed from the user**
* 2 or 3 clips of 3 to 10 minutes from different matches with a moving camera, one of them with zoom on the middle of the pitch.
* **For the search as many other pitches as possible, best 10 or more:** a minute or two of play on each, with one slow turn from
  end to end. Three pitches cannot show how often the program is sure and wrong. If that never happens on n pitches, it may still
  happen on up to 3 of n others (with 95 % confidence).
* The length and width of the pitch of each long clip, **measured independently**, for example on a satellite map. The places of
  the check points follow from them, so an error in this measure looks like an error of the program.
* If there is one, a match in which the camera was moved. This case was not simulated.
* The kind of every pitch. If youth teams will use the program, some of the other pitches should be youth pitches.
* Which camera or phone it was, about where it stood and how high, and whether stabilisation was on.
* A consent of the people filmed, as for every match.
* Best of all, one clip filmed for this check, with 5 or 6 cones at measured places away from the lines, some of them far from the
  camera, and a person who stands at each for 10 seconds: a truth that no fit has seen, with the error of the feet in it.

**Steps**
1. **Links first:** the share of the time that is linked to one and to two kept pictures, by zoom and by speed of the turn, with
   and without the people masked, how often two links contradict each other, and how far the witnesses miss. This shows wrong
   links without knowing the truth. The limits of both checks are set from it, because simulated noise is kinder than a real lens,
   shutter and blur. If the background gives no links, nothing else can help. After step 3 the share of the time with a known
   camera is taken instead.
2. **Mark the truth.** It is only for the check, and the program never sees it. On each long clip at least 30 pictures with 2 or
   more known points each, on each short one 6. They are taken at equal intervals and **not chosen by eye**: otherwise only the
   easy ones are checked. If a picture has fewer than 2 known points, the next one that has them is taken, and the report says how
   often. Every tenth picture is marked a second time later: the difference is the error of the truth itself, and the report names
   it next to the results. Three more pictures of each long clip are marked as a coach would do it, at least 10 s away from the
   others.
3. **Let the program search, without any help,** on all clips. How often is the place right (median error under 1 m, measured from
   the middle of the pitch), how often is the state `sure`, and how often is it `sure` and wrong by 2 m or more? How far is the
   size off? For every failure the report says what was missing: lines, people, the circle, or whether another place fitted
   better.
4. **Then with a little help,** where the search failed or was not sure: the size entered; one, two and four points in one
   picture.
5. Compare on the long clips: this design; the same with the size entered; the three marked pictures alone, without the search; a
   homography per view (the first version). This design is also fitted with a lens term that changes with the zoom.
6. Compare the predicted error with the real one and, as a rough check, the place of the camera with the one on the satellite map.
   Note how many positions the limit of 4 m would drop, by distance.
7. On 30 other pictures mark all people, about 600, with the point between their feet, and on 100 the ball. Measure how far the
   lower middle of the found box is from the feet, in pixels and on the pitch, and the share of people found, by their height in
   pixels, for inputs of 640, 1280 and 1920 (tiles for a 4K clip); the size of the ball in pixels, and how often the detector and
   a ready ball model (WASB, code MIT) find it.
8. Note the seconds of processing per minute of video and the memory of the card.

**A long clip passes** when, **without any help**, the camera is known for at least 60 % of its time, and on the check points up
to 45 m from the camera the median error is at most 1 m, the 90th percentile at most 2 m, and at most 5 % are wrong by more than 3
m, **and on the points from 45 to 75 m the 90th percentile is at most 4 m**. Errors are measured from the middle of the pitch, and
the error of the size is reported next to them. More than half of the pitch is farther than 45 m; the limit is wider there,
because one pixel is already 0.5 to 1 m. Every number gets an interval from a bootstrap over blocks of 30 seconds; the number
itself decides. A clip that misses only the share of the time "fails by links", any other one "fails by error". In the first table
the first row that fits counts.

| Result | What follows |
|---|---|
| All long clips pass | Part 1 as designed, with the changes of the second table |
| Some pass | The report says what is different about the others (height, zoom, lines, stabilisation, walking). The user decides whether to limit the product to such filming |
| None passes, at least one fails only by links | The links are improved (neighbours in time) and checked again before part 1. If they still fail, part 1 is not started |
| None passes, but at least half of them pass with a little help (step 4) | Part 1 is built all the same. The user is told before that a person will have to click in most matches until the search is better |
| None passes, and fewer than half pass with help | Part 1 is not started. `calibrate` is designed again |

Besides, every row that fits counts. If two of them demand different things, the more careful one is taken:

| Result | What follows |
|---|---|
| On any pitch the state is `sure` and the place is wrong by 2 m or more | The rule for `sure` is made stricter until this does not happen on any clip, and it is tried on pitches that were not used for it. Until then no state is `sure`: every pitch is marked as not confirmed |
| `sure` on fewer than half of the pitches | The further signs below are tried, the goals first |
| The three marked pictures alone are as good (90th percentile within 10 %) and the search is often wrong | The user decides whether part 1 is built without the search, with marks as the usual way (the second version of this design) |
| From 45 to 75 m, the 90th percentile of the error of the geometry (check points) and of the feet (step 7) together, as the root of the sum of their squares, is over 4 m, or more than a third of the positions there would be dropped | The report names the height of the camera from which it would hold, and the guide for filming demands it |
| A lens term that changes with the zoom lowers the 90th percentile by 10 % or more | It becomes part of the camera model |
| Masking the people adds 5 % of the time or more | `camera` gets the boxes of `detect` and starts after it |
| Fewer than 80 % of the check points are inside the limit that should hold 90 % | The factor of the predicted error is raised. If one factor does not fit all clips, a plain rule by distance replaces it |
| Less than 90 % of the people of 40 px or more are found with every input | Labelling and training for people come before `track` |
| Ball found in less than 30 % of the pictures in which a person sees it | Part 2 begins with labelling and training a ball model, not with rules for events |

**Further signs, only if the search is not sure often enough.** They are candidates and evidence for the same score, never the
answer itself.
* *Goals.* Posts are never worn, and both goals together tell where the ends of the pitch are. *Simulated*, 72 matches, every goal
  found in 80 % of the pictures in which it is in sight, and 3 false small ones: the best answer was right in 52 instead of 43,
  and the program was sure in 46 instead of 36, never wrong by 2 m or more. The length was off by more than 3 m in 1 of these 46
  instead of 8 of 36. The ready detectors for people do not know goals. A model that finds things by their name would be tried on
  the 24 kept pictures only, so its speed does not matter.
* *A ready network for the lines,* of those whose code has a free licence (for example TVCalib, MIT). All of them were trained on
  television pictures.

Clips of two or three matches do not prove that it works everywhere, and the report must say so. Before weights are downloaded,
the user is asked, with the source, the size and the licence.

### How to film (for the clips now, later a page for the coach)
* **As high as possible.** Nothing in the program helps the far players as much. *Simulated*, 45 to 75 m away, size of the pitch
  measured, 90th percentile of the error and share of positions over the limit: 4.8 m and 51 % from a height of 2 m, 2.6 m and 9 %
  from 3.5 m, 1.5 m and 0 % from 6 m. The search needs it as well: from 2, 3.5 and 6 m the best answer was right in 20, 37 and 43
  of 48 matches, because from low down the circle is only a thin stripe in the picture.
* On a tripod near the halfway line, some metres behind the touch line, so that **the centre circle** is often in the picture:
  without it the program is never sure. Do not walk.
* Landscape. One lens for the whole match: no switch between 0.5x, 1x and 2x. Stabilisation off if possible.
* At the start one slow sweep over the whole pitch, about a minute. Turn slowly.
* If it is easy, measure the pitch on a satellite map, once for each pitch. The program can do without it, but the places near the
  ends become more exact.

## 8. Errors

| Case | What happens |
|---|---|
| Too few links: walking, fog, only grass in the picture | Gaps with a reason, a warning minutes after the upload. The video and events added by hand still work |
| The program finds a wrong pitch and is not sure | The scheme is marked as not confirmed, and nothing else uses it. The coach sees the drawing and clicks |
| The program finds a wrong pitch and is sure | The most dangerous case, because nobody is asked. *Simulated*, this happened in 1 of 325 cases (see section 13). Part 0 measures how often it happens on real pitches. The drawing can always be looked at and corrected |
| A person says yes to a wrong pitch | It cannot be ruled out. The page shows four directions before it takes a yes |
| The centre circle is worn away or never in sight | The state is never `sure` |
| A point marked wrongly | It is left out and named; the coach sees the drawn pitch |
| A foreign line taken for a line of the pitch | Its white goes on past the end of the drawn line, and that counts against it. If it still wins, mostly the size is wrong and not the place |
| The camera was moved at half time | Far away: the pictures before and after it are searched on their own. A little: `unsure` with a warning, and the coach enters the moment. If the program does not notice it, a part of the match is wrong and nobody is told. Not simulated |
| A link to a wrong place in the background | For a moment: the second link contradicts it, and the moment is not used. Between two kept pictures: the witnesses contradict it, and the link is dropped |
| All links of a picture and its witnesses are wrong in the same way (a long fence with equal posts and nothing else in sight) | No check of the links can see this. The drawn pitch does not fit on this picture, and a person can see it. Not simulated |
| Wrong size of the pitch | The places stay right, measured from the middle; near the ends and the sides they are off. *Simulated*, matches in which the program was sure: measured from the middle 2 % of the places were wrong by more than 3 m, measured from a corner 24 %. With a size entered wrongly by 2 to 8 m (24 usual matches) the best answer was right in 13 instead of 19, and the program was sure in 12 instead of 17, never wrong by 2 m or more. |
| The wrong kind of pitch is entered | The scale comes from the markings. If a circle of 8 m is taken for one of 9.15 m, all distances come out 14 % too long, and the program does not notice it. *Simulated*, `full` and `u14` entered the wrong way round: sure in 15 of 24 matches each, and wrong in all 30 by 2.8 to 4.6 m. A comparison with the other tables would have shown only 4 of them. So the page shows the kind in words, and an entered size that does not fit the kind is refused. When `nine` is confused with one of the others, the height of the people gives it away: the program was sure in none of 96 such matches, and in 14 without this rule. Adults on one of the two smaller pitches are mostly too tall for the rule as well: there the state stays `unsure` until a person says yes |
| No plausible place of the pitch | The state is `none`: no positions, a warning. The coach can mark points |
| A box without visible feet | No position for this moment |
| Memory of the card | Half the batch, at most 3 attempts |
| Weights missing or changed | The stage fails for good, with the name of the file |
| Storage or database away | As today (`outage.py`) |

## 9. Tests and measurements

No test needs a graphics card or real footage.

* **A drawn match.** A pitch with lines and a textured background is rendered with a known camera that turns, zooms, sways and has
  a lens. `views`, `camera`, `calibrate` and `positions` must find the known places within a set limit **without any help**, and
  must report gaps where the camera is covered. Cases: every kind of pitch, worn and foreign lines, a youth pitch on the same
  turf, no centre circle, children, a crowd along the touch line, a game on one half only, a wrong mark, a wrong size, a camera
  that is moved at half time, a group of pictures without a link, wrong links between kept pictures, a whole picture tied to a
  wrong place, common points next to the horizon. This is the main test: the truth is known exactly.
* The state: over many drawn matches with the kind entered right, a pitch that is `sure` is wrong by 2 m or more in at most 1 of
  100 cases, and a right pitch is `sure` as often as in section 13. This takes hours, so it is run by hand when `calibrate`
  changes; the tests of every commit take a few matches.
* A pitch that is not confirmed: `read.team_state` has no rows, the answer of the agent has the warning, `media` has the label,
  also for a guest. A "yes" brings the rows without a new run, a "no" takes them away. A run with placeholders keeps its rows.
* The shown run: a run with a new correction, kind or size replaces it when it ends, also when two of them end in the wrong order;
  any other later run does not, and neither does one that failed or was cancelled.
* The predicted error: about 90 % of the drawn positions are inside the limit that should hold 90 %.
* Reader: variable frame rate, 60 pictures a second, rotated phone video, a wrong size in the database, a video that starts later
  than its sound, a read from the middle, cancel, a slow consumer. Its times are compared with the 720p copy.
* `track`: people who stand still while the camera turns keep their track. `teams`: spectators stay out; swapped colours of the
  kits swap A and B.
* `game_state` and the viewer: no position in a gap, no team shape with too few players, 7 a side.
* Corrections: before `views` has ended, while other stages run, while `calibrate` waits for a worker or works, after a run is
  over; a size that the lines contradict; pictures in the order A, B, A again, B with zero points; a repeated request. They must
  not start `views`, `detect` or `camera` again, and a correction starts at most one run, also when the request is repeated.
* A run that was not over at the migration is cancelled, a finished one is still shown, and a new one works.
* Lock file: scheduler without weights, worker with a wrong file.
* The graph, the placeholders, the upgrade of an existing database, `smoke.py` with placeholders.

Measured in part 1 on the clips of part 0: what the table of section 7 measures, for the finished stages. **Not measured, and not
claimed:** quality of tracking over a match (HOTA) and of events. That needs labels which do not exist yet.

## 10. Order of work

Part 0 first, with its report. Stop here if the tables of section 7 say so. Part 1 is four plans, and after each of them the
pipeline works as before with placeholders:

* **A. Ground:** the migration, kind and size of the pitch and players per side, size of the picture as shown, `probe`, the
  reader, the formats of the files, the three new stages as placeholders, the table of points and lines in the sport plugin, the
  new warnings (`WarningCode`), numpy, scipy and opencv in the shared image.
* **B. Where the pitch is and where the camera looks:** `views`, `camera`, `calibrate` with its search, `positions`, the state of
  the pitch in the database and in the answers of the agent, the requests for the check and the corrections, the page. Checked
  with the drawn match, which also gives the boxes and the paths of its people.
* **C. People:** lock file, second image, `detect`.
* **D. The moving scheme:** `track`, `teams`, `game_state`, `viewer_chunks`, the sentence of the agent, the switch to the real
  set, a whole match from upload to the 2D scheme, `docs/architecture.md` and `docs/runbook.md`.

B and C can be built in any order, because the drawn match gives `calibrate` its people. On a real video it needs `detect`, so its
state means something only when both are finished.

**After part 1** a person of the project looks at the first 60 real matches with the state `sure`, on the same page as the coach.
No match waits for it. If none of them is wrong, fewer than 5 % are (with 95 % confidence); if one is, the rule is made stricter.
The first candidate is a lower limit for the height of the camera: in the simulation the one wrong pitch and 4 of the 19 that were
off by 1 to 2 m came from a camera 2 m high.

**What does not have to wait for vision.** Events, metrics and the agent need positions, not video. There are open positions of
real matches, for example seven matches of the Bundesliga with all players and the ball 25 times a second, CC BY 4.0. With them
the rules for events and the answers of the agent can be built and checked against real football now, and errors like ours can be
added on purpose to see which ones matter. This is a separate document, if the user wants it.

## 11. Later parts, in short

**Part 2, ball and events.** Stage `ball` with a model over several pictures at up to 30 a second. `track` makes one path of the
ball: seen, interpolated or unknown. A ball in the air gets no position, because the mapping is right only on the ground. But its
fall is a measure of length that does not come from the pitch: with `full` and `u14` confused it would seem to fall with 8.6 or
11.2 m/s² instead of 9.8. This is too rough to find the kind of the pitch, but it may be enough to doubt a wrong one. Possession
only while the ball is seen and the nearest player is within the measured error. Football events by rules. The flag `synthetic`
goes away. The agent needs three things then: a window that lies in a gap does not count as "nothing happened"; an answer about
moments says how many of them were seen; with `team_sides_unknown` it refuses questions about "we" and "they". Events that follow
from places get the same rule in the database as `team_state`: none without a confirmed or sure pitch.

**Part 3.** A model for the lines and the goals, so that the program is sure more often (every pitch that a person has confirmed
or corrected gives labels for it, if the consent includes training); pitches for 5 and 7 a side; a model of appearance for players
who come back; a better ball; volleyball.

## 12. What is not known

* Everything about quality: nothing was run on real footage.
* **Whether the search works on real pictures.** This is the biggest risk of the design. In the simulation the white points come
  from lines, own or foreign, and all of them are found where the line is thick enough. A real picture also has nets, shoes,
  adverts, shadows and glare, and lines that are half worn. Part 0 looks at this early.
* How often the centre circle is in sight and still white on amateur pitches. The state `sure` depends on it.
* Whether the youth pitches that will be filmed have the measures of the English guide.
* Whether real backgrounds (trees, houses, an empty field) give enough common points. The simulation takes this for granted, and
  everything rests on it.
* How much the lens term of real cameras changes with the zoom. *Simulated*: a strong change (about 1 % at the corner when zoomed
  in) makes the usual error almost three times as large (0.53 m instead of 0.20 m), and the predicted error is then too small (83
  % of the positions inside the limit that should hold 90 %).
* Stabilisation in phones moves the picture inside the frame, which the camera model does not know. A phone may also switch its
  lens by itself.
* How the weights do on people of 30 to 70 px, and whether 12 GB and the default limit of 2 hours per stage are enough with the
  real reader.
* The licences of the ready weights in full. The licences of the code of D-FINE, RF-DETR (Apache-2.0), ByteTrack and WASB (MIT)
  were read on GitHub. The page with the weights of WASB names none. Public sets such as SoccerNet and SportsMOT have terms for
  research only or unclear ones, so they are not used for training.
* The agent was never run with a real language model.

## 13. The simulation

A camera with known numbers looks at a drawn pitch; the program gets only what it would get in life. **It is not a forecast for
real video**: it shares its assumptions with the camera model of this design (one lens term, no stabilisation), common points of
the background are always found, with an error of 1 px, it is known which of them lie on the ground, and nothing is white except
lines. The scripts are not in the repository; the drawn match of section 9 takes over their cases.

Common to all: camera 3.5 m high and 6 m behind the touch line, sway 5 cm (the fit allows 30 cm), an ordinary lens (term -0.02), a
quarter of the lines worn, 3 or 4 foreign lines. A worn line is missing completely, all others are white from end to end; one test
below has lines with holes instead.

### Finding the pitch without help

All pitches here are full ones, and the program knows that, but neither the place nor the size (95 to 109 m by 58 to 71 m). It
gets the links, the white points of lines at least 1 px thick, and the boxes of 9 to 15 people in 110 moments, a tenth of them
outside the pitch. The players of a match are 1.76 m tall on average, give or take 5 cm (children 1.45 m), and the program does
not know it: it assumes the same usual height for all. Errors are those of places in the kept pictures, measured from the middle
of the pitch, without the error of tying a moment. So these numbers cannot be compared with the second table. "Right" is a median
error under 1 m, "wrong" is 2 m or more.

| Conditions (48 matches each) | The best answer is right / 1 to 2 m off / wrong | The program is sure | Of these right / 1 to 2 m off / wrong |
|---|---|---|---|
| Good lines: a tenth worn, no foreign ones | 46 / 1 / 1 | 41 | 41 / 0 / 0 |
| Usual | 37 / 3 / 8 | 30 | 29 / 1 / 0 |
| Usual, lines seen from half a pixel on | 39 / 3 / 6 | 33 | 31 / 2 / 0 |
| Usual, camera 6 m high | 43 / 1 / 4 | 30 | 30 / 0 / 0 |
| Usual, camera 2 m high | 20 / 6 / 22 | 19 | 14 / 4 / 1 |
| Usual, camera in the hands (sway 30 cm) | 31 / 7 / 10 | 32 | 29 / 3 / 0 |
| Usual, children (1.45 m) | 38 / 3 / 7 | 31 | 30 / 1 / 0 |
| Usual, 25 spectators along the near touch line | 38 / 2 / 8 | 31 | 30 / 1 / 0 |
| Usual, 14 people on the next ground | 28 / 2 / 18 | 27 | 25 / 2 / 0 |
| Usual, and the lines of one or two youth pitches across the halves | 23 / 2 / 23 | 22 | 20 / 2 / 0 |
| Bad lines: half of them worn, 7 or 8 foreign ones | 22 / 9 / 17 | 16 | 14 / 2 / 0 |
| Bad lines, spectators and people on the next ground | 14 / 3 / 31 | 13 | 12 / 1 / 0 |
| **All 576** | **379 / 42 / 155** | **325** | **305 / 19 / 1** |

* The rule for `sure` was chosen on the first 288 matches (24 under each condition). The other 288 were only used to check it: the
  program was sure in 153 of them, and of these 141 were right, 11 off by 1 to 2 m, and one was wrong (2.5 m, camera 2 m high).
* Without the rule about the circle, by the score alone, the program would have been sure in 443 matches and wrong in 61 of them.
* The people matter: without them (96 matches under four conditions) the best answer was right in 31 instead of 50, and the
  program was sure of one wrong pitch.
* Lines with holes (48 matches, up to 60 % of every line missing in pieces of 3 m): the best answer was right in 27 instead of 32,
  and the program was sure in only 12 instead of 26, never wrong by 2 m or more. Real lines are probably more like these.

### How exact the geometry is

These numbers are from the second version of this design, where the start came from two marked pictures: up to 6 points each,
clicks with 2 px of error. They show what the camera model gives once the pitch is found. Errors on moments that nobody marked:
median, and share over 3 m. 16 simulated matches, the same for every row. Together with the other tests of the complete design
these were 480 fits of 64 different matches, and every one got a solution. In one match half of the positions were wrong by 6 to
16 m, with a right size and with a wrong one. The program gave each of them a predicted error of more than 20 m, so it would have
dropped them all. In all other matches at most 9 % were wrong by more than 3 m.

| Two marked pictures | Size wrong by up to 4 m, not noticed | Size measured |
|---|---|---|
| Homography per view (first version) | 1.36 m, 13.0 % | 0.61 m, 3.2 % |
| One camera, marks only | 1.01 m, 3.4 % | 0.50 m, 2.1 % |
| One camera, marks and the lines on the marked pictures | 0.63 m, 0.7 % | 0.20 m, 0.2 % |
| The same with three pictures | 0.48 m, 0.8 % | 0.17 m, 0.5 % |
| **One camera, marks and lines in every picture where only one can be meant** (nearest to this design) | **0.43 m, 0.3 %** | **0.15 m, 0.0 %** |
| Half of the lines worn, 7 or 8 foreign lines: marks only | 0.91 m, 4.0 % | 0.63 m, 2.6 % |
| Half of the lines worn, 7 or 8 foreign lines: marks and the lines on the marked pictures | 0.84 m, 0.5 % | 0.24 m, 0.0 % |

**What the table says:** most of the gain comes from the white lines. They pull on the one common camera, so lines on two pictures
help all of them. One camera by itself is not the gain: in the program that made the first row, which kept only 4 pictures, it
gave 1.32 m, 15.2 % and 0.62 m, 5.3 % from the marks alone, no better than a homography per view. The second row comes from the
later program, which keeps about 9 pictures.

The second version of this design claimed 2 % instead of 28 % over 3 m. This was wrong: the simulated lens folded far points back
into the picture. On the same 24 matches, size measured, a homography per view gives 27 % with the old lens and 2 % with the
corrected one. The error is corrected, and all simulated numbers of this document were computed again.

Without the error of the feet the predicted error of the row in bold was too small (71 % of the positions inside the limit that
should hold 90 %). How much sway the fit should allow hardly matters: on the same matches, size measured, 10 cm gave 0.1 % over 3
m with a still camera and 1.7 % with a real sway of 30 cm, and 30 cm gave 0.2 % and 1.3 %.

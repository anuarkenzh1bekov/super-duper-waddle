# Computer vision for a moving camera: design, second version

Status: the user approved the first version on 2026-12-28 and then asked for a better one. This is the better one; it waits for
approval. Nothing in this document is built, and nothing was run on real footage. Numbers marked *simulated* come from section 13.

It describes the whole graph in short and parts 0 and 1 in detail. Part 2 (ball and events) and part 3 get their own documents.

**What changed against the first version**

| First version | Now | Why |
|---|---|---|
| Every view of the camera has its own mapping to the pitch (a homography) | One camera for the whole match: one place, one lens, and for every picture a direction and a zoom | Pictures help each other, and the lens is part of the model. *Simulated*, two marked pictures, size of the pitch known: 2 % of the positions are wrong by more than 3 m instead of 28 % (a best case, see section 13) |
| Nobody notices when a picture is tied to a wrong place of the background | Every moment is tied to two pictures, and the two must agree. Links between the kept pictures are checked by the pictures in between, and no single point can pull the camera away | A gap is better than a wrong position. *Simulated*: one wrong link among about 21 spoiled all 16 matches without these rules and none with them |
| The coach marks points in up to three rounds, up to 6 pictures each | The coach marks 2 or 3 pictures and confirms which drawn lines lie on real ones | A confirmed line gives many exact points for one click. *Simulated*: 56 % less error when the size of the pitch is right (0.21 m instead of 0.48 m), 37 % less when it is wrong, almost nothing when half of the lines are worn as well. So the size comes first |
| The first question comes after the search for people | A quick look at the video asks after minutes, and says early when the filming is not usable | Nobody waits an hour to hear that the video does not fit |
| The size of the pitch is 105 x 68 m for every match (there is no way to enter it) | A person enters it, and the program checks it | *Simulated*: a size that is wrong by up to 4 m, if nobody notices it, makes the error three times as large (0.67 m instead of 0.21 m) |
| An error is a number per moment | An error belongs to every position: near players are exact, far ones are not | One moment has both |
| No trusted moment: the run fails | The run waits and says why, or goes on without positions if the coach wants it | A failed run explains nothing |

## 1. Goal and limits

Replace the placeholder stages with real ones for amateur matches filmed with **one camera that turns and zooms**. A camera that
does not move is the simple case of the same design. Football comes first, volleyball in part 3.

Given: offline processing, one graphics card with 12 GB, one developer, no labelled footage.

What stays: the engine (dispatcher, runner, cache, watchdog), the database as the place of the state, the scheme of the agent.

**Supported camera:** it stays in one place, on a tripod or in the hands of a person who does not walk, and turns and zooms. It
may be moved to another place now and then, for example at half time. A sway of about 30 cm is part of the model, so a person may
hold the camera. *Simulated*: with a real sway of 30 cm, 2.1 % of the positions are wrong by more than 3 m, the same with a slow
drift of 1.5 m over the match, and 1.7 % with a still camera. A camera that walks is not supported. Such moments should become
gaps, but the program does not always see it: from afar a slow walk looks like a turn.

**Not in part 1:** ball, possession, events, metrics, totals per player, detection of the halves, roles of players, volleyball, a
user interface.

### What was chosen and what was not

| Question | Chosen | Not chosen, and why |
|---|---|---|
| Where the pitch is in the picture | One camera model, fitted to the marked points, the confirmed lines, and the common points of the pictures | **A homography per view**: see above. **Pulling the drawn pitch to the nearest white line everywhere**: lines of other pitches on the same turf attract it; *simulated*, a third of the positions was wrong by more than 3 m, and its own check did not notice. **A trained model for the lines**: needs labelled pictures; PnLCalib and No-Bells-Just-Whistles are GPL-2.0. It is part 3 |
| Which picture the detector sees | The original, reduced to at most 1920 x 1088 | The 720p copy: one pixel of it is 1.5 times larger on the pitch, and that is the main error of far players |
| Reading the video | Several stages read it, each for its own purpose | One stage for all: a change of one model would repeat everything |
| Data per picture | Files in the storage | Rows in Postgres: about 1.35 million boxes per match (10 pictures a second, 25 people, 90 minutes) |

## 2. The graph

```
probe                                            -> proxy, views, detect, (part 2: ball)
probe + views                                    -> camera
views + marks of the coach                       -> calibrate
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
| `views` | cpu | 1 picture in 2 s | **new**: a quick look, the pictures to mark, how they hang together |
| `detect` | **gpu** | 10 pictures a second | real: people and the colour of their shirts |
| `camera` | cpu | the same pictures | **new**: ties every moment to a picture of `views` |
| `calibrate` | cpu (was gpu) | no | real: where the camera stands and where it looked |
| `track` | cpu | no | real: paths of people in the picture |
| `positions` | cpu | no | **new**: paths in centimetres of the pitch, each position with its error |
| `teams` | cpu (was gpu) | no | real: only people on the pitch |
| `game_state` | cpu | no | real: shape of the teams, visible share of the pitch |
| `viewer_chunks` | cpu | no | real: the 2D scheme |
| `events`, `metrics`, `clips` | cpu | no | empty results until part 2 |
| `ball` | gpu | up to 30 a second | part 2, not in the graph before |

`views` ends minutes after the upload. The coach can mark at once, while `proxy`, `detect`, `camera` and `track` go on. Only
`positions` and everything after it wait for `calibrate`. `calibrate` needs only `views` and the marks, so the drawn pitch can be
looked at before the long stages are over. New marks repeat `calibrate`, `positions` and what follows them, never a stage that
reads the video.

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
| Size of the pitch in the fit | within about 0.5 m of the entered one |
| Size of the pitch in the check, a second fit in which it is free | the entered one is doubted when the found one differs by more than 1 m and by more than three times its uncertainty; with an uncertainty over 2 m or a difference over 8 m the check says nothing |
| A mark is left out | more than 9 px off after the fit, at 1080p; the worst one goes first, then the fit is repeated |
| A white line is looked for | within 20 px of the drawn one, at 1080p |
| A position is used | predicted error up to 4 m (see `positions`) |
| A track goes on after an interruption | up to 2 s |

### views
* Takes one picture in 2 seconds, finds points of the background on it (reduced to 720 lines) and compares it with the pictures
  kept so far. A picture that cannot be linked to any of them is kept too. **Then more pictures are kept until 98 % of all
  pictures looked at are linked to two kept ones**, because later every moment needs two. People are not masked: they are few and
  move differently, so RANSAC drops them.
* Links the kept pictures with each other and stores the common points. **Every such link needs witnesses:** other pictures looked
  at that are linked to both of its ends. The way over a witness must end where the direct way ends. A link that most of its
  witnesses contradict is dropped, one with fewer than three witnesses is not trusted, and a picture without a trusted link counts
  as not linked. *Simulated*, one or two wrong links in a match: all 48 were found, and 14 of 640 good ones were lost as well.
  When all links of one kept picture led to the same wrong place, but not those of the witnesses, this picture was cut off in all
  16 matches; without the check none of them got a solution.
* Offers about 6 pictures for marking: sharp, the widest first (they show the far side of the pitch, and without it the width
  cannot be checked), spread over the directions of the camera **and over the time**, one from the first and one from the last
  third of the match. Otherwise nobody would notice that the camera was moved. The coach may take any other kept picture as well.
  A group of pictures that is not linked with the others gets a picture of its own if it is more than a tenth of the match.
* Says early what is wrong with the filming, as warnings of the run, which are visible at once: too few links
  (`filming_not_linked`), blurred or dark (`filming_unclear`), too close (`filming_too_close`).
* Output: `views.json` (time, share of the match, links), `links.npz`, `key_NNNN.jpg` in full size. The pictures show people. They
  are kept and deleted as all files of a run: with the match, or 30 days after a run was stopped (`failed_run_files_keep_days`).

### calibrate
* Input: `views`, the marks of the match and the size of the pitch. For every picture its last saved marks count, and only for the
  video on which they were made. If a new version of `views` does not keep a marked picture any more, its marks are not used and
  are named.
* **Everything is fitted together:** one place of the camera with a small sway, one term for the lens, and for every kept picture
  direction, tilt, roll and zoom. What it must explain: the marked points, the confirmed lines (measured on the white pixels next
  to where the page drew them), and the common points between pictures. A common point inside the drawn pitch counts as a point of
  the ground, every other one as a point of the background.
* **How far away the background is, is one more unknown of the match.** When a camera sways by 30 cm, a fence 50 m away moves by
  10 px in the picture, and by more when it is zoomed in. A fit that takes the background for endlessly far away mistakes this for
  a turn. Single points are nearer or farther than the usual distance; this counts as error, but only in the direction in which
  the sway moves them. *Simulated*, camera in the hands: 2.1 % of the positions were wrong by more than 3 m, and 3.8 % without
  this unknown; from the marks alone 2.3 % and 29.5 %. With a fence 3 to 12 m behind the pitch it was 2.4 %, with a background 150
  to 400 m behind it 3.0 %.
* **No single point decides:** the pull of every mark and every common point is limited (see the limits). *Simulated*, without
  this rule and without the witnesses: common points next to the horizon, where one pixel is very far, outweighed the marks, and 3
  of 16 matches got no solution; with one wrong link in addition none got one.
* A confirmed line is measured in a narrow band around the drawn one. If two white lines lie in this band, the line is not used
  and is named.
* **Usually there is one place of the camera. If it was moved, for example at half time, the coach says when.** Each part then has
  its own place and needs its own marks. The program cannot see this in the background: from afar a step to the side looks almost
  like a turn. But when the marks of early and late pictures fit alone and not together, the run waits with the reason
  `camera_moved`.
* The start comes from the marks alone. For every marked picture, cameras all around the pitch are tried, and **each other marked
  picture is placed by its own marks** for that camera. The four places that explain all marks best are fitted in full, with the
  pictures without marks placed over the links, and the best **plausible** one wins. *Simulated*: in 448 fits (64 different
  matches) it was never a false one. With a right size at most 10 % of the positions of a match were wrong by more than 3 m.
* A mark that contradicts the others is left out and named by its picture and its point, and the stage goes on. *Simulated*, one
  wrong mark in a match: all 32 were found, and no right one was left out. If more than a quarter of the marks would have to go,
  it waits.
* **The size of the pitch is checked** by a second fit in which it is free. If the size found there is clearly another one (see
  the limits), the run waits and names it. The coach takes this size, or enters the old one again; then the old one counts as
  confirmed, and the run goes on with the warning `pitch_size_differs`. *Simulated*, 61 matches with a size wrong by more than 1
  m: 57 were noticed, in 2 the check said nothing, 2 were missed (wrong by 1.7 and 2.5 m), and in 11 of the 57 the named size was
  itself wrong by more than 1 m. A right size was never doubted (64 matches, in 7 of them the check said nothing). So a measured
  size is better than a named one. A coach who does not know the size can take the named one. If the check says nothing, the
  warning is `pitch_size_not_checked`.
* **It waits for input** with a `reason`: `no_marks` (no picture of the match is marked), `pitch_size` (not entered or doubted,
  with the size that fits in `fits_cm`), `too_few_points` (no picture with four points in general position), `marks_do_not_fit`
  (with the marks that contradict in `left_out`), `camera_moved`, `no_solution`. There is no counter and it never fails because of
  the marks. Waiting is never cached. A part of the match without marks does not make it wait: that part is a gap.
* The coach can say "go on without positions". Then the stage ends with the warning `no_positions`, and the whole match is a gap.
  Video and events added by hand work.
* Output: `calibration.json` (camera, pictures, their uncertainty, marks left out) and `overlay.json` (for every kept picture the
  lines of the pitch in pixels, and how much of them lies on white).

`needs_input`:
```json
{"kind": "calibration", "reason": "no_marks",
 "pictures": [{"t_ms": 61200, "file": "runs/<run>/views/a1/key_0003.jpg", "width": 1920, "height": 1080, "share": 0.34}]}
```
`file` is built from `ctx.upstream("views").prefix`: a reused result lies under the run that made it.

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
* Works in the picture, with the motion of the camera removed, so it does not wait for the coach. Matching in two steps, first the
  sure boxes and then the weak ones, as in ByteTrack (MIT).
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
  `calibrate`. Where this is not possible, the moment has a reason: `no_link`, `one_link`, `links_disagree`, `fast_turn`,
  `no_marks` for a part of the match or a group of pictures that nobody marked, or `skipped`.
* **The two links check each other.** If the directions of the camera that follow from them differ by more than three times their
  uncertainty, the moment is not used. A wrong link, for example to a fence whose posts all look the same, would otherwise move
  all players and nobody would notice. *Simulated*, a fifth of the moments tied to a wrong place: 20 % of the positions were wrong
  by more than 3 m without this check and 1.7 % with it. It cost 2.5 % of the moments of a match without wrong links. A moment
  with only one link must agree with a checked moment at most 1 s away, carried over by the motion that `camera` has measured,
  otherwise it is not used either (this was not simulated).
* Feet are the middle of the lower edge of the box. Without `feet_seen` there is no position.
* Centimetres of the pitch, smoothed within a track, never across a gap. The size of the pitch that was used is in the output, and
  the later stages take it from there.
* **Every position has a predicted error:** the distance that should hold the true place in 90 % of the cases, `sqrt((2.15 * s)^2
  + (1.65 * 3 * m)^2)`. Here `s` is the uncertainty of the fit at this place (one standard deviation, times a factor from part 0),
  `m` is how many metres one pixel is there, and 3 px is the error of the feet. The feet count in one direction only, away from
  the camera, hence 1.65 and not 2.15. *Simulated*, 88 to 90 % of the positions were inside, also with bad lines or with a camera
  held in the hands, but only 76 % (72 % with bad lines) when a wrong size was not noticed. A position over the limit is dropped.
  The number is for the program only. It is not shown and not used in answers of the agent until part 0 has compared it with real
  errors.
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
instead of the list in a gap. An empty list means that nobody was seen.

### events, metrics, clips
They write empty lists, not invented data. They stay marked `synthetic`, and so does every run of part 1: without the flag the
agent could answer "no shots" about a match in which nobody looked for shots. Today the agent says about such a run that its data
is made up. The sentence becomes: "Events and numbers of this match do not come from the video yet, so they do not show what
happened on the field". That is right for empty and for invented data. `finalize` has no invented data and becomes an ordinary
stage.

## 5. Database and API

One migration:
* `stage_run.stage` allows `views`, `camera` and `positions`, and `stage_run.external` keeps the outside inputs of a stage (see
  "Marks"). **Runs that are not over are cancelled:** they lack the rows of the new stages, and their files have the old form. A
  new run is started by hand; today there are only runs with placeholders.
* `core.manual_calibration`: one row per picture as today, plus `lines` (names of the confirmed lines) and the video it belongs
  to.
* `core.match`: `pitch_source` (`default`: only the size usual for the sport; `entered`; `confirmed`), `players_per_side`,
  `camera_moved_ms` and `skip_positions`.
* `calibration_segment` loses `h_matrix`; `source` and the error stay. The placeholder that writes it moves to `positions` in the
  same commit.
* `team_state.visible_share`, also in `read.team_state`.
* `perception.run`: `pitch_length_cm` and `pitch_width_cm`, the size that the run used.

**Size of the pitch.** `POST /matches` accepts `pitch: {length_cm, width_cm}` and `players_per_side`; `PUT /matches/{id}/pitch`
sets the size later. `calibrate` never replaces it silently. **The size also belongs to the run that used it:** `calibrate` writes
it to the run, and the agent, the corrections and the view of events take it from there (empty: the size of the match, as today).
So the size can be corrected at any time, a run that is already shown stays right in itself, and the next run uses the new size.
Every entry wakes a waiting `calibrate`, whatever it waits for. `confirmed` is only the same size entered again as the answer to
`pitch_size`. Every stage that reads the size or the number of players from the match, real or placeholder, has it in its key,
because both can change now.

**Marks.** `POST /matches/{id}/calibration`:
```json
{"pictures": [{"t_ms": 61200, "points": [{"image": [812.0, 440.5], "name": "centre"}], "lines": ["touch_far", "halfway"]}],
 "camera_moved_ms": [2760000]}
```
* 0 to 12 points per picture. Zero points take a picture back.
* **A point has a name and no centimetres** (today it has centimetres): its place follows from the size of the pitch, which may
  still change. The sport plugin gets a table of the named points and lines, and `calibrate` has the version of the plugin in its
  key (`uses_plugin`). With fewer than 11 players a side only the corners, the outer lines, the halfway line and the centre are
  offered, because the other markings have no fixed places there.
* Accepted **as soon as a run of the match has finished `views`**, also when nothing waits; `t_ms` must be one of its pictures.
  Before that the answer stays `no_input_expected`.
* The answer lists the runs that take the marks: those whose `calibrate` is not finished; a waiting one goes on at once. If there
  is none, the marks are kept for the next run, and that one takes everything up to `camera` and `track` from the cache.
* `{"skip_positions": true}` is "go on without positions". New marks take it back.
* The key of `calibrate` contains the latest marks of **every** picture, the size with `pitch_source`, `camera_moved_ms` and
  `skip_positions`. Today it is only the last row of the match.
* **The marks in the key are the marks that are used.** The dispatcher writes them to `stage_run.external` together with the key,
  and the runner hands this copy to `calibrate`. Otherwise marks that come while the stage waits for a worker would be saved under
  the key of the old ones. **When `calibrate` ends, also when it ends by waiting, and its copy is not the latest any more, it goes
  back to `pending`.** The same holds when its result comes from the cache. This and the saving of marks happen under the lock
  that a change of the match takes (`core.lock_match(id, true)`; the weaker one that a run takes lets both through at once), so no
  mark is missed and no run waits for something that is already there.
* The old body goes away. No client in this repository uses it; the tests that send it (`test_api.py`, `test_api_failures.py`,
  `test_api_repeats.py`) move to the new one. The tests that know the old graph or put marks into the table themselves change as
  well: `test_dag.py`, `test_engine.py`, `test_engine_failures.py`.

`GET /matches/{id}/calibration` returns the pictures with their addresses, the marks, and the newest fit with the run it belongs
to. When `calibrate` is done, these are the drawn lines and the marks left out. When it waits, these are the reason, the marks
left out and the size that fits; they come from `needs_input`, because a waiting stage saves no files. Only the admin marks, and
only the admin may read these files today, so the access rules do not change.

**The page for marking.** There is no user interface in this repository, so part 1 has one static page for the developer. The
names and places of the points and lines come from the sport plugin.
1. Enter the size of the pitch. If `calibrate` names another one later, take it or confirm the own one.
2. Choose a picture; click a point and then its place on the plan. A magnifier helps: far away one pixel is up to a metre. If the
   camera was moved, enter when.
3. From the fourth point on, the page draws the whole pitch over this picture (a fit of one picture, in the browser).
4. Switch off the lines that do not lie on a real white line. Send.
5. After `calibrate` the page shows the drawn pitch on **all** kept pictures, also those nobody marked, and first the ones whose
   drawn lines lie on white the least. It also shows the place of the camera on the plan: the coach knows where it stood. If it
   does not fit, mark one more.
6. If no run takes the new marks any more, the page starts a new one, and the coach makes it the shown one (both exist: `POST
   /matches/{id}/runs`, `POST /runs/{id}/activate`).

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

It comes first and changes nothing in the project. Its question: **do two or three marked pictures give good positions for a
moving camera?** Scripts and clips are in a folder outside the repository. The geometry is written as plain functions without a
database, so that part 1 can take it over. Only the report comes here, `docs/experiments/<date>-camera-check.md`, with numbers and
without pictures of people.

**Needed from the user**
* 2 or 3 clips of 3 to 10 minutes from different matches with a moving camera, one of them with zoom on the middle of the pitch.
* The length and width of each pitch, **measured independently**, for example on a satellite map. The check points use the same
  size, so they do not see an error in it.
* Which camera or phone it was, about where it stood and how high, and whether stabilisation was on.
* A consent of the people filmed, as for every match.
* Best of all, one clip filmed for this check, with 5 or 6 cones at measured places away from the lines, some of them far from the
  camera, and a person who stands at each for 10 seconds: a truth that no fit has seen, with the error of the feet in it.

**Steps**
1. **Links first, without any marks:** the share of the time that is linked to one and to two kept pictures, by zoom and by speed
   of the turn, with and without the people masked, how often two links contradict each other, and how far the witnesses miss.
   This shows wrong links without knowing the truth. The limits of both checks are set from it, because simulated noise is kinder
   than a real lens, shutter and blur. If the background gives no links, marks cannot help. After step 3 the share of the time
   with a known camera is taken instead.
2. Mark 3 pictures for the fit, as the page would offer them. Mark at least 30 other pictures per clip, with 2 or more known
   points each. These are only for the check. They are taken at equal intervals, at least 10 s away from those three, and **not
   chosen by eye**: otherwise only the easy ones are checked. If a picture has fewer than 2 known points, the next one that has
   them is taken, and the report says how often.
3. Fit with 2 and with 3 pictures in four variants: a homography per view (the first version), one camera with marks only, marks
   and confirmed lines (this design), and lines used automatically in every picture where only one line can be meant. This design
   is also fitted with a lens term that changes with the zoom.
4. Compare the size and the place of the camera found by the fit with the real ones, and the predicted error with the real one.
   Note how many positions the limit of 4 m would drop, by distance.
5. On 30 other pictures mark all people, about 600, with the point between their feet, and on 100 the ball. Measure how far the
   lower middle of the found box is from the feet, in pixels and on the pitch, and the share of people found, by their height in
   pixels, for inputs of 640, 1280 and 1920 (tiles for a 4K clip); the size of the ball in pixels, and how often the detector and
   a ready ball model (WASB, code MIT) find it.
6. Note the seconds of processing per minute of video and the memory of the card.

**A clip passes** when, with this design and 3 marked pictures, the camera is known for at least 60 % of its time, and on the
check points up to 45 m from the camera the median error is at most 1 m, the 90th percentile at most 2 m, and at most 5 % are
wrong by more than 3 m, **and on the points from 45 to 75 m the 90th percentile is at most 4 m**. More than half of the pitch is
that far away; the limit is wider, because one pixel of a click is already 0.5 to 1 m there. Every number gets an interval from a
bootstrap over blocks of 30 seconds; the number itself decides. A clip that misses only the share of the time "fails by links",
any other one "fails by error". In the first table the first row that fits counts.

| Result | What follows |
|---|---|
| All clips pass | Part 1 as designed, with the changes of the second table |
| Some clips pass | The report says what is different about them (height, zoom, stabilisation, walking). The user decides whether to limit the product to such filming |
| None passes, at least one fails only by links | The links are improved (neighbours in time, automatic lines) and checked again before part 1. If they still fail, part 1 is not started |
| All fail by error | Part 1 is not started. `calibrate` is designed again |

Besides:

| Result | What follows |
|---|---|
| A simpler variant is as good (90th percentile within 10 %) | The simpler one is built |
| Automatic lines lower the 90th percentile by 20 % or more, without more errors over 3 m | They are added to part 1 |
| From 45 to 75 m, the 90th percentile of the error of the geometry (check points) and of the feet (step 5) together, as the root of the sum of their squares, is over 4 m, or more than a third of the positions there would be dropped | The report names the height of the camera from which it would hold, and the guide for filming demands it |
| A lens term that changes with the zoom lowers the 90th percentile by 10 % or more | It becomes part of the camera model |
| Masking the people adds 5 % of the time or more | `camera` gets the boxes of `detect` and starts after it |
| Fewer than 80 % of the check points are inside the limit that should hold 90 % | The factor of the predicted error is raised. If one factor does not fit all clips, a plain rule by distance replaces it |
| Less than 90 % of the people of 40 px or more are found with every input | Labelling and training for people come before `track` |
| Ball found in less than 30 % of the pictures in which a person sees it | Part 2 begins with labelling and training a ball model, not with rules for events |

Clips of two or three matches do not prove that it works everywhere, and the report must say so. Before weights are downloaded,
the user is asked, with the source, the size and the licence.

### How to film (for the clips now, later a page for the coach)
* **As high as possible.** Nothing in the program helps the far players as much. *Simulated*, 45 to 75 m away, size of the pitch
  measured, 90th percentile of the error and share of positions over the limit: 4.8 m and 49 % from a height of 2 m, 2.7 m and 9 %
  from 3.5 m, 1.6 m and 0 % from 6 m.
* On a tripod near the halfway line, some metres behind the touch line. Do not walk.
* Landscape. One lens for the whole match: no switch between 0.5x, 1x and 2x. Stabilisation off if possible.
* At the start one slow sweep over the whole pitch, about a minute. Turn slowly.
* Measure the pitch on a satellite map.

## 8. Errors

| Case | What happens |
|---|---|
| Too few links: walking, fog, only grass in the picture | Gaps with a reason, a warning minutes after the upload. The coach goes on without positions; the video and events added by hand still work |
| A point marked wrongly | It is left out and named; the coach sees the drawn pitch |
| A foreign line confirmed as a line of the pitch | It should contradict the points, and then it is left out and named. This was not simulated; the drawn match of section 9 tests it |
| The camera was moved at half time | The coach enters the moment, or the marks of early and late pictures contradict each other and the run asks. A part without marks is a gap |
| A link to a wrong place in the background | For a moment: the second link contradicts it, and the moment is not used. Between two kept pictures: the witnesses contradict it, and the link is dropped |
| All links of a picture and its witnesses are wrong in the same way (a long fence with equal posts and nothing else in sight) | No check of the links can see this. The drawn pitch does not fit on this picture, and the coach sees it. Not simulated |
| Wrong size of the pitch | In most cases `calibrate` notices it, waits and names the size that fits. A small error stays unnoticed |
| No solution, or a camera that is not plausible | `calibrate` waits with the reason |
| A box without visible feet | No position for this moment |
| Memory of the card | Half the batch, at most 3 attempts |
| Weights missing or changed | The stage fails for good, with the name of the file |
| Storage or database away | As today (`outage.py`) |

## 9. Tests and measurements

No test needs a graphics card or real footage.

* **A drawn match.** A pitch with lines and a textured background is rendered with a known camera that turns, zooms, sways and has
  a lens. `views`, `camera`, `calibrate` and `positions` must find the known places within a set limit, and must report gaps where
  the camera is covered. Cases: worn and foreign lines, a foreign line that was confirmed, a wrong mark, a wrong size, a camera
  that is moved at half time, a group of pictures without a link, wrong links between kept pictures, a whole picture tied to a
  wrong place, common points next to the horizon. This is the main test: the truth is known exactly.
* The predicted error: about 90 % of the drawn positions are inside the limit that should hold 90 %.
* Reader: variable frame rate, 60 pictures a second, rotated phone video, a wrong size in the database, a video that starts later
  than its sound, a read from the middle, cancel, a slow consumer. Its times are compared with the 720p copy.
* `track`: people who stand still while the camera turns keep their track. `teams`: spectators stay out; swapped colours of the
  kits swap A and B.
* `game_state` and the viewer: no position in a gap, no team shape with too few players, 7 a side.
* Marks: before `views` has ended, while other stages run, while a run waits, while `calibrate` waits for a worker or works, after
  a run is over; the same size entered twice; pictures in the order A, B, A again, B with zero points; a repeated request; "go on
  without positions". New marks must not start `views`, `detect` or `camera` again.
* A run that was not over at the migration is cancelled, a finished one is still shown, and a new one works.
* Lock file: scheduler without weights, worker with a wrong file.
* The graph, the placeholders, the upgrade of an existing database, `smoke.py` with placeholders.

Measured in part 1 on the clips of part 0: what the table of section 7 measures, for the finished stages. **Not measured, and not
claimed:** quality of tracking over a match (HOTA) and of events. That needs labels which do not exist yet.

## 10. Order of work

Part 0 first, with its report. Stop here if the tables of section 7 say so. Part 1 is four plans, and after each of them the
pipeline works as before with placeholders:

* **A. Ground:** the migration, size of the pitch and players per side, size of the picture as shown, `probe`, the reader, the
  formats of the files, the three new stages as placeholders, the table of points and lines in the sport plugin, the new warnings
  (`WarningCode`), numpy, scipy and opencv in the shared image.
* **B. Where the camera looks:** `views`, `camera`, `calibrate`, `positions`, the new request for marks, the page for marking.
  Checked with the drawn match, which also gives the paths of its people.
* **C. People:** lock file, second image, `detect`.
* **D. The moving scheme:** `track`, `teams`, `game_state`, `viewer_chunks`, the sentence of the agent, the switch to the real
  set, a whole match from upload to the 2D scheme, `docs/architecture.md` and `docs/runbook.md`.

B and C do not depend on each other.

**What does not have to wait for vision.** Events, metrics and the agent need positions, not video. There are open positions of
real matches, for example seven matches of the Bundesliga with all players and the ball 25 times a second, CC BY 4.0. With them
the rules for events and the answers of the agent can be built and checked against real football now, and errors like ours can be
added on purpose to see which ones matter. This is a separate document, if the user wants it.

## 11. Later parts, in short

**Part 2, ball and events.** Stage `ball` with a model over several pictures at up to 30 a second. `track` makes one path of the
ball: seen, interpolated or unknown. A ball in the air gets no position, because the mapping is right only on the ground.
Possession only while the ball is seen and the nearest player is within the measured error. Football events by rules. The flag
`synthetic` goes away. The agent needs three things then: a window that lies in a gap does not count as "nothing happened"; an
answer about moments says how many of them were seen; with `team_sides_unknown` it refuses questions about "we" and "they".

**Part 3.** A model for the lines of the pitch, so that the coach only confirms (every calibrated match gives labels for it, if
the consent includes training); a model of appearance for players who come back; a better ball; volleyball.

## 12. What is not known

* Everything about quality: nothing was run on real footage.
* Whether real backgrounds (trees, houses, an empty field) give enough common points. The simulation takes this for granted, and
  everything rests on it.
* How much the lens term of real cameras changes with the zoom. *Simulated*: a strong change (about 1 % at the corner when zoomed
  in) makes the usual error almost three times as large (0.56 m), without more errors over 3 m, but the predicted error is then
  too small (81 % of the positions inside the limit that should hold 90 %).
* Stabilisation in phones moves the picture inside the frame, which the camera model does not know. A phone may also switch its
  lens by itself.
* How the weights do on people of 30 to 70 px, and whether 12 GB and the default limit of 2 hours per stage are enough with the
  real reader.
* The licences of the ready weights in full. The licences of the code of D-FINE, RF-DETR (Apache-2.0), ByteTrack and WASB (MIT)
  were read on GitHub. The page with the weights of WASB names none. Public sets such as SoccerNet and SportsMOT have terms for
  research only or unclear ones, so they are not used for training.
* The agent was never run with a real language model.

## 13. The simulation

A camera with known numbers looks at a drawn pitch; the program gets only what it would get in life. It compares ways to
calibrate. **It is not a forecast for real video**: it shares its assumptions with the camera model of this design (one lens term,
no stabilisation), common points of the background are always found, with an error of 1 px, it is known which of them lie on the
ground, a confirmed line is never a wrong one, and a measured size is exactly right.

Common to all: camera 3.5 m high and 6 m behind the touch line, sway 5 cm (the fit allows 30 cm), an ordinary lens (term -0.02),
clicks with 2 px of error, up to 6 points per picture, a quarter of the lines worn, 4 foreign lines. Errors on moments that nobody
marked: median, and share over 3 m. 16 simulated matches, the same for every row, start found from the marks alone. Together with
the other tests named in this document these were 448 fits of 64 different matches, and every one got a solution. In one of them
half of the positions were wrong by more than 3 m: its size was wrong by 3.3 m, and the check of the size noticed this and named
the right one. In all others it was at most 10 %.

| Two marked pictures | Size wrong by up to 4 m, not noticed | Size measured |
|---|---|---|
| Homography per view (first version) | 1.77 m, 33 % | 0.88 m, 28 % |
| One camera, marks only | 1.06 m, 2.5 % | 0.48 m, 2.4 % |
| **One camera, marks and confirmed lines** | **0.67 m, 1.6 %** | **0.21 m, 1.7 %** |
| The same as in bold with three pictures | 0.55 m, 1.5 % | 0.17 m, 1.9 % |
| The same as in bold, and lines used automatically in every picture where only one can be meant | 0.41 m, 1.1 % | 0.13 m, 1.6 % |
| Half of the lines worn, 8 foreign lines: marks only | 0.92 m, 4.1 % | 0.58 m, 2.7 % |
| Half of the lines worn, 8 foreign lines: marks and confirmed lines | 0.88 m, 1.6 % | 0.23 m, 0.8 % |

Automatic lines gave the smallest errors of all and ask the coach for nothing. They are still only a variant of part 0: the
simulation has no other white things (nets, shoes, adverts), and without the error of the feet their predicted error was too small
(77 % of the positions inside the limit that should hold 90 %). How much sway the fit should allow hardly matters: on the same
matches, size measured, 10 cm gave 1.3 % over 3 m with a still camera and 2.5 % with a real sway of 30 cm, and 30 cm gave 1.7 %
and 2.1 %. The first row of the table and the rest of this paragraph come from an earlier program. With a wrong size, pulling to
the nearest white line everywhere left 34 % of the positions wrong by more than 3 m, the same marks without lines 8 %; a camera
near a corner was as good as one at the halfway line. The scripts are not in the repository; the drawn match of section 9 takes
over their cases.

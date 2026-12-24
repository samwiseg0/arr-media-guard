# What it does

arr-media-guard (AMG) checks every file that Sonarr or Radarr imports or upgrades. In Docker the apps post to its
*listener*, a small web server, through a **Webhook** connection, see [docker.md](docker.md). On a host they run it as a
**Custom Script**. Here *the app* is the Sonarr or Radarr that sent the file, and the *item* is its movie or series. AMG
puts each file in its *background queue* and answers the app at once. Its *worker*, the AMG process that takes the
queued jobs, then checks the file. Imports always go first.

Most fixes change only track flags and language tags, in place, with `mkvpropedit`. A repair or a subtitle change writes
the file again with the same video and audio, a *remux*. AMG never re-encodes. It checks the new file against the old
one, stream by stream, and keeps the old one for `KEEP_ORIGINALS_DAYS`, see [regrabs.md](regrabs.md#kept-originals).
Each file gets a line in the *decision log*, the file `LOG` names, with what AMG found and changed. Before a flag edit,
AMG logs the command that undoes it, see [monitoring.md](monitoring.md).

## Default tracks

Some releases set the wrong audio to play first, such as a Portuguese track on an English film. At import, AMG works out
the language and the role of every audio and subtitle track, such as main, commentary or forced. It picks the tracks
that play first by the [policy file](policy.md). It turns default flags on or off, turns forced flags off, and fixes
language tags. When the tracks give mixed signs, it changes no flag and logs the file as undecided.

## Original language flag

Matroska has an *Original language* flag. It marks the tracks in the language the film or show was made in, as against
a dub or a translation. Many releases leave it out, and some set it on a dub. At import, AMG sets the flag on each audio
and subtitle track in the original language. It takes the flag off a track in another language that has it.

- The original language is the one TMDB lists. When Radarr or Sonarr names another one, AMG changes no flag.
- AMG changes the flag only on a track whose language it is sure of. A tag alone is not enough.
  - Audio: the heard language must match the tag. When a subtitle's words matched the track at the import's subtitle
    check, that match proves the language, and AMG hears nothing more. Else AMG hears the track with its language
    detection, up to three 30-second samples, and caches the answer. A track whose tag and title name the same
    language needs no hearing.
  - Subtitles: AMG reads the text, and the language it reads must match the tag. A picture subtitle has no text, so
    its flag stays.
- When language detection is not installed or fails, no flag changes. The decision log says why.
- An untagged track keeps its flag, unless AMG tags it in the same run. A commentary and an audio description keep
  their flags. So does every track of a file TMDB does not know.
- An edit of this flag alone does not ask Plex to read the file again, because Plex does not use the flag.
- The edit is one more flag in the same `mkvpropedit` call, with the same undo line. The decision log shows it with the
  other flag edits. With `NOTIFICATION_POSTS=all` a change post says, for example, "Marked the **Japanese audio (track 2)**
  as the original language." It never posts an alert.
- Imports set it. A backfill or `--sub-check` with `--apply` sets it on the files it checks. A backfill also reads a
  file with one audio track and no subtitle when its flag may change. The deep analysis and a recheck keep the flags
  the import set, so files imported before 2.7.0 change only in a backfill.

## Commentary flag

Matroska has a *Commentary* flag, so a player can name a commentary track. Many releases title the track
"Commentary" and leave the flag out. At import, AMG sets the flag on each audio and subtitle track whose title reads as
commentary. A title of notes, such as "Production Notes" or "Trivia", gets no flag, and a flag set already stays. A
title such as "No Commentary" or "Commentary-free" marks the dialogue, so that track gets no flag. The edit is one more
flag in the same `mkvpropedit` call, with the same undo line.

## Language detection

A track can have no language tag, or a wrong one. *Language detection* is a speech model, Whisper, that hears an audio
track whose language is in doubt. The Docker image holds it, and on a host it is optional. For subtitles, AMG counts
common words in the text. An untagged subtitle takes the language of its text. An untagged audio track takes the heard
language when the item's original language, a spoken language TMDB lists, or a language Sonarr or Radarr lists for the
file, agrees. An untagged dub beside a track in the original language takes the heard language alone. A default or forced subtitle whose text reads as another language than its tag gets a new tag, when a
second sign agrees. Else an alert says its language may be wrong. When no main audio track speaks the language its text
reads as, AMG also turns off its default and forced flags. This runs at import and in the backfill.

## Subtitle match

A subtitle can belong to another episode, or show its lines early or late. At import, AMG hears two short parts of the
audio, one early and one late, and more when needed. It compares the words with each text subtitle in the language of
the audio. That covers subtitles in the file and `.srt` files beside it, called *sidecars*. This compare is the *word
check*. It needs language detection.

- AMG takes a subtitle track whose words do not match out of the file, in a remux. A sidecar that does not match gets a
  name players skip, as `Film.en.mismatch.srt.txt`. When that name and its numbered forms are all taken, it moves into
  `.<NAME>-originals`, the folder of [kept originals](regrabs.md#kept-originals). When AMG cannot remove a track, it
  stops the track playing by default and alerts.
- Before a subtitle counts as wrong, AMG also listens to the other audio tracks in its language, such as a commentary.
  A subtitle that matches one of them stays as it is, with no alert.
- A track leaves the file only when its text reads as its language. An English track that holds Dutch text stays, stops
  playing by default, and the alert says why. AMG has no word list for some languages, such as Finnish. A track in
  such a language leaves unless its text reads as another language. AMG saves the text of a removed track beside the video, as
  `Film.eng.mismatch.srt.txt`. Players skip a `.txt` file, and Radarr and Sonarr list it as an extra.
- A subtitle early or late by one amount gets new times. So does one made for another frame rate, which drifts.
  When the word check finds a subtitle off and no new times pass the checks, an alert says it seems off. An alert
  posts only where AMG heard lines three quarters of a second or more off after its moves, see
  [Timing outcome](design.md#timing-outcome). After a move, it says what moved and where lines are still off.
- The *deep analysis*, a slower subtitle check after the import, listens to the whole audio and times every line. It
  fixes a drift, a jump in the middle of the file, a stretch of lines out of sync and live captions, see
  [Whole-file timing](subtitles.md#whole-file-timing).
- Roll-up captions repeat the lines above each new line. AMG times each caption by its new line. So a roll-up track in
  sync no longer gets a false "late" alert, see [subtitles.md](subtitles.md#roll-up-captions).
- A text subtitle whose lines flash by too fast to read gets lines that stay on screen longer.
- A subtitle in another language, or one made of pictures, has no words AMG can compare with the speech. AMG times it
  against one whose words matched. An import does this while its time limit allows.

`SUBTITLES=check` only alerts. `SUBTITLES=deep` adds the deep analysis after each import. It hears the whole audio, and
takes about 16 minutes per hour of video on a recent CPU, see [design.md](design.md#subtitle-match). It waits in the background queue, and runs only while no import waits. `--sub-check` checks a library and
`--sub-time` single files, see [subtitles.md](subtitles.md).

### Mid-file jump timing

A release can add or cut a moment of the video in the middle of a file. From that point on, every line of a subtitle
shows the same amount earlier or later. That point is a *jump*. The deep analysis listens to the whole audio and finds
the line where each jump starts. Each part of the subtitle between jumps that sits half a second or more off the speech
moves onto it. It runs in the deep analysis and with `--sub-time`, see
[subtitles.md](subtitles.md#mid-file-jump-timing).

A fixed jump posts nothing. With `NOTIFICATION_POSTS=all` the change post says how many lines moved, for example "Moved
**230 lines** of the English subtitles (track 1) to their speech." A subtitle that AMG times against the speech or
another subtitle, such as one in a language no audio track speaks, gets no jump fix. When its parts sit half a second
or more apart, an alert says so, with the least and the most they sit off.

### Subtitle block timing

Sometimes only part of a subtitle is out of sync. A release might have a scene cut or added, so the lines before it are
fine and the lines after it show a few seconds early or late. AMG listens to the whole audio and finds the stretch of
lines that is off, a *block*. It moves only those lines to where the words are spoken. Lines that are already in sync
stay where they are, and lines never change order.

A long block moves on the words AMG hears. A short one also needs the moments where speech starts after a pause to
agree, or must sit further off. When those moments disagree, nothing moves. It runs in the deep analysis, and when you
run `--sub-time` on a file, see [subtitles.md](subtitles.md#subtitle-block-timing).

### Live caption timing

Live captions are typed during a broadcast. Each line shows some seconds after it is spoken, by a different amount each
time. AMG spots such a track by its changing delay. A delay that grows or shrinks steadily is a drift instead, which
one fix corrects, see [Drift timing](subtitles.md#drift-timing). AMG hears the whole audio and moves each line to where
its first word is spoken. A line it cannot place moves with the lines around it, or stays, and lines never change order.
It runs in the deep analysis and with `--sub-time`. When lines stay out of sync, an alert says how many moved, see
[subtitles.md](subtitles.md#live-caption-timing).

### Foreign subtitle timing

Some subtitles are in a language no audio track speaks, such as English subtitles on a Japanese film. When no other
subtitle in the file can time them, AMG uses the speech. It finds where people speak in the audio and fits the lines
to that. A subtitle early or late by one amount gets new times. When the opening is in sync and the rest is off, only
the part that is off moves. Song or title lines at the start or end, with no speech under them, keep their times. A
subtitle made for another frame rate drifts further off as the file plays, and AMG moves every one of its lines. When
its start or end clearly sits on speech already, AMG moves nothing and alerts instead. The moments where speech starts
after a pause must confirm the new times in both halves of the file. Else the times stay, and an alert says the
subtitles seem late. It runs in the deep analysis and with `--sub-check` and `--sub-time`, and needs language
detection, see [subtitles.md](subtitles.md#foreign-subtitle-timing).

### Incorrect subtitle identification

The same look at the speech can show that a foreign subtitle does not belong to the file. AMG leaves it as it is and
alerts. When its lines do not show while people speak, it may be from another episode or version. When its lines fit the
speech at different times in different parts, it may be from another version. A short file, sound captions, songs and
live captions with no gaps get no verdict. It runs with foreign subtitle timing.

### Long subtitle track handling

A styled fansub track, or a picture track redrawn every frame, can hold far more lines than the dialogue. AMG reads up
to 100,000 lines or pictures of each track. A read stops after 2 minutes for one track, or after 30 minutes for a read
of the whole file. A track read only in part can still get one fix of its whole timing from the word check or another
subtitle. It gets no fix from the speech and no fix of single lines, and no check judges it past the last line read, see [subtitles.md](subtitles.md#long-subtitle-track-handling).

## Subtitle character set detection

Old sidecars are often saved in an old character set, such as Big5 for Chinese or Windows-1250 for Central Europe. AMG
tries each set and keeps the first one whose text reads as a language that set writes. Else it takes the set of the
language in the file name, when the text looks right in it. Else the character set is unknown. The subtitle check
reads the sidecar in the set AMG found, and a conversion puts it into the new file with the right characters. A
conversion leaves a sidecar with an unknown set beside the new file as it is, and the alert says so. The subtitle check
skips it. A conversion also leaves a sidecar beside the new file as it is when mkvmerge would lose some of its lines or
show them wrong. When mkvmerge stops reading the sidecar, the alert names the line. One such sidecar has a line with
no blank line before the next line's number. AMG gives such a
sidecar beside an MKV no new times either, when a player shows that next line at its own time, and the alert says
why. A sidecar named .srt that holds ASS or SSA text stays beside the new file too, and the alert says so.

## Garbled subtitle repair

An old muxer could store a subtitle track in the wrong character set, so Greek "Καλημέρα" shows as "ÊáëçìÝñá". AMG
repairs such *garbled* text only when it reads as the track's language and it was UTF-8 read the wrong way, or Chinese
GBK with every line whole and every character in the common simplified set. A UTF-8 repair checks itself. A GBK repair
can miss one rare cut, which ends a line early with its right letters. A sidecar with the same lines fills in lines
the old muxer cut short. Text from an older character set, such as Windows-1250 or Windows-1256, often lost letters on
the way, so AMG takes that track out of the file. It does the same with a garbled ASS, SSA or WebVTT track, and with a
SubRip track that holds bytes that are not valid text, which every player shows as broken characters. A garbled `.srt`
sidecar gets the same repair, or else a new name. The bytes stay as they are beside the video, as
`<name>.<language>.broken-encoding.srt.txt`, or `.ass.txt`, `.ssa.txt` or `.vtt.txt` for a track in those formats.
Players skip a `.txt` file, and so does Bazarr. Sonarr and Radarr list it as a subtitle file, and Radarr may rename it
when it renames the movie. The alert "Unreadable subtitles" names each file. It runs in the deep analysis and with
`--sub-check` and `--sub-time`, see [subtitles.md](subtitles.md#garbled-subtitle-repair).

## Broken audio and corrupt video

At import, AMG decodes three samples of the audio that will play. It checks that the video is not cut short or filled
with empty data, and decodes three short parts of it. A cover picture stored as a video track never counts as the
video. A sure fault gets a second check from scratch. When that finds it
too, AMG deletes the file through the app and marks the grab as failed, so the app searches again. This is a *re-grab*.
When AMG is unsure, an alert such as "Audio may be broken" says why. A chapter that ends before it starts, or a chapter
track that an MP4 names but lacks, is no fault of the video or the audio. A video whose frames do not all stay on the
screen the same time has a *variable frame rate*. At import, one amber alert says so, and AMG changes nothing for it.
A job a backfill queued only logs it. `REGRAB` picks the faults that re-grab, and
`REGRAB_CAP` allows 30 a day by default for each Sonarr or Radarr instance. When either stops a re-grab, an alert says
so. See [regrabs.md](regrabs.md#re-grabs).

After the import, a *whole-file check* reads each file whole in the background queue. It looks for gaps of zero bytes,
as a torrent piece that never downloaded leaves, and ffmpeg reads every packet beside it. Gaps at two or more places
re-grab the file when `REGRAB` lists `video`. One gap, or an error of the full read, only alerts. That alert names the
play time of the gap or of each error, as the import's alert of one gap does. Video errors get a second read of the
video, the read a subtitle rewrite needs. When it fails too, the alert is "Damaged file", the file re-grabs when
`REGRAB` lists `damage`, and AMG never retimes or rewrites the subtitles of that file. A subtitle rewrite of the import
that cannot read the file gives the same one alert. An error of an audio decoder alerts as
"Audio may be broken". Up to 10 such errors of one decoder go to the decision log only, when a 20 s sample of each
audio track finds at most 10 more. A player plays past one bad frame at the start. The sample finds a track whose every
frame is bad. Silent PCM audio is zero bytes too, so in
an MKV, MP4 or MOV file with PCM audio a gap counts only where the full read breaks. The check takes about the time the
NAS needs to send the file once. See [design.md](design.md#whole-file-check).

## Restore after a bad upgrade

When the broken file was an upgrade, the re-grab puts the old file back from the app's recycle bin, if it checks clean.
Turn the bin on, on the media's file system. `--selftest`, the Test button of the app's connection and the listener's
start check warn when it is off or out of reach. With `KEEP_REPLACED=true`, AMG keeps its own hard link of each file a
grab may replace, so no bin is needed. AMG turns on On Grab in the app's connection for that, at the listener's start
and in the nightly audit. The kept files sit in the hidden folders `.<NAME>-originals` and `.<NAME>-recycle`, each with
a `.plexignore`, so Plex never lists them. See [regrabs.md](regrabs.md#restore-after-a-bad-upgrade).

## Wrong content

A release can hold another film or episode. After the flag edit of an import, AMG checks the file against TMDB and the
app. It compares the audio language, the runtime, and the year and title in the release name. Each sign scores points,
and two points mark the content as wrong. An episode's runtime counts as a sign when the file runs under 0.6 or over
about 1.67 times its listed runtime. A long episode in an animated series is often a live-action remake that landed
in the wrong slots. AMG re-grabs it only when `REGRAB` lists `content`. Else an alert "Wrong
content, re-grab is off" names each sign. For an episode, AMG reads the episode title from the release's NFO file or
name. When it belongs to another episode, an alert "Maybe the wrong episode" names both. A title such as
"<Series> 30" or "Episode 30" belongs to the episode that Sonarr titles "Episode 30". A series that starts each season
at "Episode 1" counts per season, so the number names an episode of the imported episode's season. A number equal to
the imported episode's place in the whole series names that episode. When no single episode has the title, and the
imported episode is an "Episode N" of another number, the alert says the numbers differ. That alert never re-grabs.

## Burned-in subtitles

Some releases have subtitles *burned in*, drawn into the picture itself. A Japanese film with English subtitles burned
in shows each line twice when an English subtitle track is on too. A release with Chinese subtitles burned in shows text
that most viewers cannot read.

Every import gets a quick check. AMG listens to ten short parts of the audio and looks at frames during speech and
during quiet moments. Subtitles show while people talk, so a file with text mostly during speech gets flagged. The quick
check never changes anything. When it flags a file, or cannot tell, the file waits in the background queue for the full
check. The full check finds the speech in the whole audio, runs a text detector on 40 frames during speech and 40 in
quiet parts, and reads the language of the lines. A Korean recognizer reads the lines that the Chinese one cannot. HDR video always gets the full check, because the quick check misses
text on it. So does an MKV file without cues, its seek index, because the quick check cannot seek in it fast.

Text that comes back on 3 or more occasions, such as a nameplate or a sign on a show's set, is no subtitle. An occasion
is a run of frames with the same text, each at most 20 seconds after the one before. A subtitle line shows for a few
seconds, so it makes one occasion. The full check reads all of the text only when it finds a burn-in. The rule can
only take a burn-in away.

- **A second look.** When AMG finds a full burn-in and can read its language, it checks again on different frames. If
  the second check disagrees, or cannot tell, AMG changes nothing and the alert says the problem was not confirmed.
- **English subtitles over audio in another language.** AMG turns off the default and forced flags of every English
  subtitle track that is on, so only the burned-in lines show. The alert says what is burned in and what changed. AMG
  edits flags only in MKV files, so a file in another container keeps its flags, and the alert says so.
- **Subtitles in another language.** AMG re-grabs the file, the same way as for broken audio, when `REGRAB` includes
  `burned_in`. Otherwise the alert title ends with "re-grab is off".
- **The title's own language.** Some movies and shows have subtitles in their own language in every release, such as
  Chinese text on a Chinese film. AMG re-grabs these once. If the next copy has them too, AMG keeps it and alerts.
- **Alert only.** AMG only alerts when it cannot read the language of the text, or when English text shows over audio
  with no language tag.
- **Log only.** English subtitles over English audio, burned-in text during only part of the speech, and files with no
  burned-in subtitles only go to the decision log. Partial burn-ins are mostly translated signs or lines in another
  language, which viewers want to see.

`BURNED_IN=check` only alerts, and `off` turns the check off. When AMG turns off English subtitles, it marks the file.
The deep analysis, rechecks, flag backfills, `--sub-check --apply` and `--sub-time` then keep them off. A new copy of
the movie or episode clears the mark. To check a file by hand, run `arr-media-guard --burn-in <file>`. It changes
nothing, see [commands.md](commands.md#check-for-burned-in-subtitles).

The check uses the language detection install and four text models of 27.9 MB. The Docker image includes them, and a
host install fetches them, see the [README](../README.md#install-on-a-host). The quick check uses about 8 to 15 CPU
seconds for an SD to 1080p file, and about 50 for a 4K remux. In testing it added 2 to 10 seconds to an import, and up
to about 80 seconds for a 4K file on a busy host. The full check runs before the deep analysis, so it reads the speech
of the whole audio itself. It takes a median of about 44 CPU seconds for an SD file, 100 for 720p, 160 for 1080p and 11
minutes for a 4K remux. The second look reuses the speech the first one read.

## Header repair

A Matroska file can carry a wrong header, such as a wrong length or a missing seek index. It can also hold junk data at
its end, or a layout the Matroska rules forbid. One case is a track list that sits after the video data where no index
at the start points to it. MediaInfo then shows no tracks. Another is a second index that lists more than the video
data. AMG also holds the elements outside the video data to the Matroska standard, RFC 9559. It finds a version number
below the elements the file uses, a value out of range and an element out of its place. It also finds a few bytes past
the end of the file's data. A SubRip subtitle, the text format of `.srt` files, can run past the end of the video. After
a video check finds no real damage, AMG repairs the file in a remux. It trims those lines, or removes a track made for
another cut. Other subtitle formats cannot be trimmed, so an alert names them. It runs at import and in a backfill with
`--apply`. `HEADER_REPAIR=false` turns it off.

## Cover track

Some MKV files store the poster of the film as a second video track, and some players show it in place of the film.
When every frame of that track is the same image, AMG moves the image into the file's cover art, `cover.jpg`, in the
same rewrite as the subtitle fixes. It proves the video and audio stay the same and the cover art holds the same
bytes. The file keeps one copy of each picture. A track whose picture an attachment holds already goes. Tracks that
repeat one picture go too, and share one attachment. A file that has other cover art keeps a track of a new picture.
A move that fails leaves the file as it is and posts an alert. See [design.md](design.md#cover-track).

## Conversion

AMG can turn a file in another container, such as AVI, MP4, M4V, TS or WebM, into Matroska. The streams stay the same,
and the sidecars go into the new file. A subtitle whose words do not match the audio stays out. AMG checks every stream
of the new file, packet by packet, before it removes the source file. Every packet must also sit in the file near its
time, as in the source. In an MP4 with HEVC, MPEG-1 or MPEG-2 video,
mkvmerge would drop the last frames when a subtitle or audio track ends first. AMG reads such a video on its own, so it keeps
every frame. An MP4 VobSub track with no picture size (a width or a height of 0) stops the conversion before the
remux, because ffmpeg
cannot read such a track in an MKV. The alert says so, and the source file stays. An AVI with audio that mkvmerge cannot
read, such as WMA, stays too, and the alert names the audio format and the track. An MP4 subtitle track must hold its
text in UTF-8.
A track with any line in an older character set, such as Windows-1256, shows as garbage in every player. AMG removes
it from the MKV and saves its bytes as they are beside the video, as `<name>.<language>.broken-encoding.srt.txt`.
Players skip a `.txt` file, and so does Bazarr. Sonarr and Radarr list it as a subtitle file, and Radarr may rename it
when it renames the movie. An alert names each such track and its file. `CONVERT=true` turns it on for imports and for
the jobs a backfill queues, and `--convert` for a backfill. When the conversion of an import shows a damaged source, AMG re-grabs only when `REGRAB`
lists `damage`. Else the alert title ends "re-grab is off". Subtitle text that does not read is never damage. See
[commands.md](commands.md#convert-files-into-matroska).

## Backfill and scans

Commands run the checks over the files you already have, see [commands.md](commands.md). `--backfill --apply` queues
each file of every instance, and the worker checks it as an import, after the imports. With no `--apply` it only names
the files. A plan option runs the flag backfill, which fixes the default tracks and language tags. `--check` runs every check of an import on
the files you name, also dry unless you add `--apply`. `--check-audio` and `--check-video` look for
broken audio or corrupt video, and only read. The nightly audit reviews the day's edits, and removes kept files older
than `KEEP_ORIGINALS_DAYS`. No command re-grabs.

## Recheck after an update

A new version of AMG can fix a subtitle problem that an older one only reported. AMG saves the result of each file's
subtitle check, so a later `--sub-check` skips that file. Without a recheck, the file would never get the fix.

Each saved result records which checks ran, their versions and what each found. A new version names the checks it
improved, and which old results each change can fix. At the first start of the new version, AMG finds those files and
queues one recheck for each. The container log and the decision log get one line with the count:

```
arr-media-guard: recheck: this version can improve the subtitle check of 12 files checked before. They wait in the background queue for a recheck.
```

On a host install, the first nightly audit of the new version queues them, and they run after the next import.

The rechecks wait in the background queue with every other job. Imports always go first. After them come the burned-in
subtitle checks, the whole-file checks, the deep analyses and the rechecks, `BACKGROUND_WORKERS` at a time. A recheck repeats the check
that saved the result, and never checks deeper. A file that only an import checked gets the import's subtitle checks
again, and no more.
`SUBTITLES` decides what a recheck may do, as for an import. At `check` it only alerts, and a later
`--sub-check --apply` makes the fix. AMG posts an alert of one kind once for a file. So at `check`, a recheck posts
nothing when an alert of the same kind posted for the file before. At `fix` or `deep` it fixes. At `off` it does
nothing. It keeps the flags an earlier run set. Its fixes and alerts look like those of an import.
`RECHECK_ON_UPDATE=false` turns it off.

The recheck covers only files with a saved result. A file the subtitle check never saw needs one `--sub-check` run. A
recheck reaches only the results whose findings the new version can fix. 2.8.0 rechecks every result that the deep
analysis or `--sub-time` saved, once, because its whole-file timing can fix any of them. A file with no text subtitle
in the audio's language gets that recheck too, and hears nothing. A recheck of a result that an import or
`--sub-check` saved runs at that depth. It never listens to the whole audio, so it cannot make the fixes of the deep
analysis, see [Whole-file timing](subtitles.md#whole-file-timing). Such a file needs
`arr-media-guard --sub-time <file> --apply`.
`--backfill <instance> --sub-check --recheck` checks files again by hand, whatever their saved result says, see
[commands.md](commands.md#dry-runs-and-the-backfill).

Results saved by 2.4.0 and older record no checks, so they do not count. The first `--sub-check` after the update
checks every file once more, and the update queues no recheck for them.

## Subtitle hunter

Some foreign films have no English subtitle track. `arr-media-guard-subhunt radarr --ids 123`, with 123 the film's
Radarr movie id, looks for another release of that film that has one. It downloads each candidate through SABnzbd,
outside Radarr, and checks it. A download must have an English full or SDH subtitle track and working audio in the
film's original language. Its runtime must be within 10 percent of the listed one. With `--apply`, Radarr then imports
it. A rejected download is deleted, and the old file stays. It needs `SABNZBD_API_KEY` and `NEWZNAB_API_KEY`, see the
[settings](../README.md#subtitle-hunter) and [design.md](design.md#subtitle-hunter).

## Alerts

AMG posts a Discord alert for each problem it leaves unresolved, when `DISCORD_WEBHOOK` is set. A fix that failed, a fix
a setting turned off, and a doubt all post, once for the same file. A problem AMG fixed goes to the decision log and
syslog only. Examples are a removed or repaired subtitle and new subtitle times. A re-grab posts, because AMG deleted a file
from the library, and the app may find no other copy. With `NOTIFICATION_POSTS=all`,
AMG also posts each change it makes to a file, unless an alert already says it. `NOTIFICATION_POSTS` can also list
single posts by name, see [Post names](../README.md#post-names). Imports, the burned-in subtitle check,
the deep analysis and the recheck post alerts. A conversion that a stop left unfinished gets an alert too, when the
worker starts or a `--convert` run finds it. `--check --apply`, the jobs a backfill queues and the flag backfill's `--apply` post the alerts of a file with an
item. `--sub-check` and `--sub-time` post nothing else. A scan or the audit posts one summary when it finds a problem.
`arr-media-guard --test-discord` posts a test message and prints Discord's answer.

An alert that names two or more subtitle tracks or subtitle files shows each one as a bullet, with all its sentences.
The decision log and syslog keep the same words as plain text.

Each alert shows two short fields side by side, under its text and above the item and file. **Check** names the check
that found the problem. The checks are Import check, Burned-in subtitle check, Deep analysis, Recheck, Backfill check,
Command line check, Worker start and Command line run. Backfill check is a job that `--backfill --apply` queued, and
Command line check is `--check`. Command line run is the flag backfill. Worker start and Command line run also name a
conversion that a stop left unfinished, when the worker starts or in a `--convert` run. **Stopped at** names the step
where AMG's fix stopped. The steps are the same for every kind of alert.
A subtitle shows one step, the furthest its fix reached.

| Stopped at | What it means |
| --- | --- |
| Converting to MKV | The conversion of the file to MKV failed or stopped part way. |
| Hearing the speech | AMG could not hear enough of the speech to time the subtitles. |
| Finding the shift | AMG heard the speech, but no one time shift fits the subtitles, as when parts of the file are off by different amounts. |
| Testing the fix | AMG worked out new times or new text, but the result did not pass its check, so the subtitles stay as they were. |
| Writing the file | The fix was ready, but writing it into the file failed or was skipped. AMG skips it when the file is larger than `REPACK_MAX_GB`, or the disk has less free space than twice the file's size. It also skips a file with a second hard link, such as the download client's copy. A track flag change stops here when AMG cannot write the file. That alert names each change AMG could not make, and the next run that applies makes them once the file is writable. |
| Replacing the file | A re-grab of the broken file, putting the old file back, or the app taking a converted file in place of the original did not finish. |

Alerts name a track by its language and its role, as a player lists it: "the English SDH subtitles (track 3)". The roles
are SDH, forced, dub, commentary and audio description. A subtitle of song lyrics in the original language has no
role word. Its title names it, as in "the English subtitles (track 3, "Songs")". An alert adds the track's own title
in quotes only when the title adds something, cut at about 40 characters. A title that only repeats the language,
the codec or the role is not shown. AMG never changes a track's title in the file.

An alert where AMG tried no fix shows only Check. That is a doubt, a check that only reports, or a fix that a setting or
the daily re-grab limit turned off. A change post, the audit post and a scan summary have neither field. The alert of a
TMDB key that failed has neither, and neither does the alert that the state store was broken and moved aside. Nor do the
subtitle hunter's posts.

With `SUBTITLES=deep`, each problem gets one alert. The import holds back its subtitle alerts, because the deep analysis
checks those subtitles again. The deep analysis then posts once, and only what it still finds wrong. A subtitle problem
it fixes gets no alert. With `NOTIFICATION_POSTS=all` it gets the one post of the change. A held alert still posts when
nothing judged its subtitles again. That happens after an error, when AMG could not hear the audio or its listening
stopped part way, or when `SUBTITLES` is `off` by then. It shows the Check and Stopped at of the import. With `HOOK_WORKERS` or `BACKGROUND_WORKERS` at 2 or
more, it also posts when the deep analysis crashes three times. With both at 1, a deep analysis that crashes the worker
runs again at the next start, and its held alert waits. A held alert waits with the deep analysis job in the background queue, so a
restart keeps it. When the app renames or moves the file, the deep analysis asks the app where it is and checks it
there. A held alert goes unposted only when the app replaced the file, or the app says it no longer has the file for
that item. When the app lists the file where AMG cannot see it, as while a mount is down, the held alert posts. With
`NOTIFICATION_POSTS=all`, each change the import made posts once, such as a removed track or a flag it turned off. A held
alert that posts names the change itself. Otherwise the change posts on its own. Every other alert of the import posts
at once, such as wrong content, broken audio or video, and a failed flag change.

## Service checks

When the listener starts, it checks each Sonarr and Radarr, and Plex, Discord, TMDB, SABnzbd and the indexer where the
setup uses them. `--selftest` runs the same checks. Each check asks once and changes nothing. A service that does not
answer, or refuses its key, gets a warning line that names it. While `BURNED_IN` is on, it also checks that the
burned-in subtitle check can run. AMG keeps running, see [commands.md](commands.md#service-checks).
# vidrag 0.9.0 evaluation record

The candidate found an expected passage in the first five results for **31 of 31 answerable queries** in the fixed set. It also returned an unrelated passage for **1 of 4 unanswerable queries**. These figures measure passage retrieval. Two separate live checks below examine what the answer model did with the passages it received.

Tested 2026-12-01, revision `a70521a`. The tests used disposable databases with synthetic content, plus one public captioned video for the media import check.

## How the distance limit affected search

![Two charts compare positive hits and negative false hits at each distance limit. Counts are also listed in the table below.](retrieval.svg)

| Query set | Distance limit | Expected passage in top 5 | Mean reciprocal rank | Unanswerable query returned a result |
|---|---:|---:|---:|---:|
| Fixed | 1.00 (default) | 31/31 | 0.9839 | 1/4 |
| Fixed | 0.98 | 31/31 | 1.0000 | 0/4 |
| Fixed | 0.95 | 30/31 | 0.9677 | 0/4 |
| Fixed | 0.90 | 28/31 | 0.9032 | 0/4 |
| Fixed | 0.85 | 26/31 | 0.8387 | 0/4 |
| Supplemental | 1.00 | 8/8 | 0.8750 | 5/8 |
| Supplemental | 0.98 | 8/8 | 0.8750 | 3/8 |

Each run rebuilt the same 11-document corpus, with local embeddings (`BAAI/bge-small-zh-v1.5`) and hybrid search (RRF constant 60). A positive hit requires at least one expected passage in the top five. Mean reciprocal rank averages the inverse rank of the first expected passage across answerable queries, counting misses as zero. For an unanswerable query, any returned result counts as a false hit.

At the default limit, a high-speed rail fare question retrieved an ETF passage through vector search alone (distance 0.997672). A limit of 0.98 excluded it. Lowering the limit further began to drop relevant passages. We then wrote 16 supplemental questions using the same documents, fixed their expected answers and compared 1.00 with 0.98. Three supplemental negatives still returned results at 0.98, including a shareholder meeting question where the company matched but the venue was absent. The candidate ships with 1.00. The supplemental questions test the proposed setting on the same corpus; a different corpus would give a stronger check.

To repeat the sweep, use a disposable checkout with the project dependencies and embedding model installed. Run `python scripts/eval_retrieval.py --k 5 --max-dist 1.00` from its root and repeat for each limit in the table. For the supplemental runs, replace `scripts/eval_corpus/golden.jsonl` in the disposable copy with the supplemental questions. The harness appends a summary to that copy's evaluation history. To redraw the figure, run `python docs/evaluation/plot_retrieval.py` with Matplotlib installed. [Fixed corpus and questions](../../scripts/eval_corpus/) · [Supplemental questions](supplement.jsonl) · [Per-question ranks, false hits and live answers](results.json)

## What the answer model did

Two fresh conversations used the candidate's retrieval and answer code at the default distance limit. Both used `claude-haiku-4-5-20251001`. Each case ran once. We checked the actual text against the source and the question.

| Case | Evidence supplied to the model | Observed answer |
|---|---|---|
| Rail fare | The sole result discussed an ETF and contained no fare. | Declined to quote a fare. It also inferred that the library mainly contained investment material, a claim the retrieved passage could not support. |
| Retry limit | A synthetic tutorial states at 0:48–1:01 that after three failed retries a person takes over. | Correctly gave both facts and cited S1 with the source title and enclosing chunk interval, 0:12–1:48. |

Total reported usage was 2,891 input tokens and 315 output tokens. These two checks cannot establish an overall answer accuracy rate. An earlier eight-question run with Sonnet 4.6 and a Haiku judge recorded 4/8 faithful answers, 2/8 with complete citations and 8/8 with attribution, plus one successful refusal. It used an earlier fixture, so its scores and these two cases do not form a before/after series. [Tutorial transcript](../../scripts/eval_corpus/videos/vid_agent_selfdebug.json) · [Earlier answer evaluations](../../scripts/eval_corpus/answer_history.jsonl)

## Installation and recovery checks

### Earlier Raspberry Pi deployment

The July 11 project record describes a physical Raspberry Pi 4 (4 GB) importing a YouTube video after captions failed: it downloaded audio, transcribed it with Groq and stored the result. It also records a phone question with source attribution, service recovery after reboot, a local backup restore and an encrypted SFTP/NAS recovery with a database integrity check. The Nov 19 handover records version 0.9.0 running on the Pi. These observations establish use on real hardware. The July record gives no transcription error rate or throughput figure.

The candidate and the original 0.9.0 source have identical transcription code, retrieval code, Dockerfile and dependency declarations. Fresh builds can resolve different package versions. The candidate also changes database restore from a file swap to a SQLite write transaction. The December tests below cover the revised restore on Linux amd64 and emulated ARM64. A physical Pi test would answer the narrower question of how the revised restore behaves on that hardware.

The original August 6 retrieval record used the same 11 documents, 35 queries and default distance limit as the December rerun. Both found a relevant passage for 31/31 answerable queries (MRR 0.9839) and returned a result for 1/4 negatives. [Original retrieval history](../../scripts/eval_corpus/eval_history.jsonl)

### Candidate checks

| Stage and environment | What was exercised | Observation |
|---|---|---|
| Nov 29, earlier Windows candidate | Local SQLite, text and vector search, backup and restore | Storage checks passed. A separate restore attempt ended with WinError 32 during cleanup. Its underlying exception was not captured. Thirteen reported repeat passes did not reproduce the failure. |
| Dec 1, restore-fix candidate on Linux amd64 via Windows Docker Desktop | Clean build, empty database, submit a note over HTTP, search and read via MCP; back up one note, add a second, restore and restart | Search and MCP found the original note. Restore returned the count to one; the count persisted after restart. Two earlier harness runs stopped on CLI path setup and numeric job-ID handling. |
| Dec 1, public candidate ZIP in a fresh Chrome session | Follow the Windows README, complete first-run setup with provider keys blank, submit a synthetic note and reload | Searching for 十二毫米 returned the original observation. An earlier check expected text outside the displayed search excerpt; the final check matched the title and distinctive phrase. |
| Media import | Submit Blender's public Sintel video through the YouTube adapter | Detected 888 seconds and 26 manual caption segments. The ingest job completed. |
| Encrypted backup | Upload synthetic SQLite backup via rclone crypt to a second local WebDAV container and retrieve it | Encrypted remote names, matching round-trip checksum, SQLite integrity and the restored test value were verified. The earlier physical NAS recovery used SFTP. The December candidate was checked with WebDAV. |
| Linux ARM64 under emulation | Build image, start empty, ingest, search, read via MCP, back up, restore and restart | Passed under emulation. Physical Raspberry Pi startup, resource use and recovery remain untested on this candidate. |
| Audio without captions | Run the synthetic 3.819-second speech sample through audio preprocessing | Converted to one 3.924-second upload part. No live Groq request was made. Transcription followed by retrieval remains open. |

### Visual indexing before and after the repair

Reanalysis can discard a previously searchable visual passage. In a disposable database, a silent video had one indexed passage before reanalysis. When the replacement embedding step failed, the source still appeared ready, but its previous passage and vector were gone and search returned nothing. A successful reanalysis of the same fixture retained one searchable passage. This check used a simulated embedding failure.

In separate disposable databases, an image post and a silent video each reached the ready state and returned one searchable passage when thumbnail storage was available. When that directory could not be created, both imports were marked failed, yet each left one passage and one vector. A subsequent search returned the failed source in both cases. The local test used synthetic frame descriptions and fixed embeddings with the real ingest, database and retrieval code. It establishes the failure path; its frequency in real libraries is unknown.

The release candidate repeats these cases after the repair. Failed reanalysis retains the old passage and vector. Successful reanalysis replaces the visual passages and preserves audio. Failed image and silent-video imports leave zero passages, vectors or search hits. The regression tests also cover repeated imports, empty analysis, partial writes, caption-only fallback, and older databases containing failed sources. [Offline regression tests](../../scripts/verify_visual_index.py)

For a library created before the fix, this read-only query counts retained passages per failed source. Search excludes these rows even when they remain on disk.

```sql
SELECT s.source_id, COUNT(*) AS retained_passages
FROM sources AS s JOIN chunks AS c ON c.source_id = s.source_id
WHERE s.status = 'failed'
GROUP BY s.source_id;
```

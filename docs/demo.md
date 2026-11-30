# Explore the library with sample data

![First-time setup, saving a sample rainfall note, and finding its text in the library](demo.gif)

This recording uses one synthetic note in a fresh installation. Searching
for `十二毫米` returns the measurement from the saved text.

Install the Python dependencies from the repository root, then run `python scripts/preview_ui.py`. Open the local URL printed by the script and use the temporary login shown in that terminal. Inspect the example sources and the Notes tab, including the merged note and its sources. Stop the preview with Ctrl+C.

The preview uses a temporary database with seeded examples and placeholder provider keys. To try the notebook search shown in the recording, follow the [local installation steps](../README.md#run-it-locally). Text notes and local search work with both provider keys blank. Groq enables speech transcription and Anthropic enables generated answers.

For transcription vocabulary, use the example in `data/vocabulary.example.txt` as a starting point and enter your own terms in the admin page. Real vocabulary, media, database files and backups stay with your installation.

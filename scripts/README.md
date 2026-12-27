# Scripts

This directory contains utility scripts for the lionagi project.

## Available Scripts

### 1. Code Concatenation and Compression (`concat.py`)

To run codebase concatenation and compression:

1. Ensure you have `uv` installed in your environment. You can install it using pip:
   ```bash
   pip install uv
   ```

2. The script uses `OpenRouter` to conduct compression, you need to have
   `OPENROUTER_API_KEY` set in your `.env`. You can get it from
   [OpenRouter](https://openrouter.ai/).

3. Install the required dependencies and run:
   ```bash
   uv run scripts/concat.py
   ```


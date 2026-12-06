# Contributing to InstaFlow Studio

Thanks for helping improve InstaFlow Studio!

## Local Development

1. Create a Python 3.11+ virtual environment and install dependencies:
   ```bash
   pip install -r requirements.txt
   ```
2. Run the offline unit & integration test suite:
   ```bash
   python -m unittest discover -s tests -v
   ```
3. Run the privacy & secret hygiene scanner before committing:
   ```bash
   python scripts/privacy_check.py
   ```

## Guidelines

- Keep `requirements.txt` lean so the `lite` Docker profile stays compatible with 1 vCPU / 1 GB RAM VMs.
- Gate heavy ML or headless browser imports behind lazy imports so `lite` users are never blocked.
- Never commit `.env`, `data/`, cookies, SSH keys, or personal account IDs.

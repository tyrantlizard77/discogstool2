# Homebrew dependencies.  Install them all with:  brew bundle
# (Linux equivalents are in README.md, "System Dependencies".)

brew "ffmpeg"     # dt_process: FLAC decoding, EBU R128 loudnorm, AIFF/ALAC encoding
brew "fribidi"    # dt_label: lets Pillow shape Devanagari, Arabic and Hebrew
                  #   titles; without it they print with letters out of order
brew "node"       # tests/test_extensions.py runs the popup harness under node;
                  #   sign_extension.sh needs npm for web-ext

# Optional:
# brew "flac"         # tests only: TestDecodeFlac checks ffmpeg against flac -d
# brew "normalize"    # dt_process --legacy-normalize only
# brew "python@3.13"  # any Python >= 3.9 works, but a Homebrew Python finds
#                     #   fribidi by itself; the macOS one needs
#                     #   DYLD_FALLBACK_LIBRARY_PATH (see README)

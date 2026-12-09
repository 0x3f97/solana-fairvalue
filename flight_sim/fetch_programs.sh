#!/bin/sh
# Dump the live mainnet Phoenix programs (read-only RPC call, public data) for the LiteSVM suite.
set -eu
mkdir -p phoenix-programs
solana program dump -u mainnet-beta EtrnLzgbS7nMMy5fbD42kXiUzGg8XQzJ972Xtk1cjWih phoenix-programs/phoenix_eternal.so
solana program dump -u mainnet-beta EMBERpYNE6ehWmXymZZS2skiFmCa9V5dp14e1iduM5qy phoenix-programs/phoenix_ember_program.so
solana program dump -u mainnet-beta RiSeVw3ZjNfsaXPRb4mgaqYaEEt41pNNJoDvVh7pgQj phoenix-programs/phoenix_hawkeye.so
solana program dump -u mainnet-beta F1ightu9cujFYo34k9CabifLrJT8qzfDVM2Q7BqhJn2W phoenix-programs/phoenix_flight.so
shasum -a 256 phoenix-programs/*.so

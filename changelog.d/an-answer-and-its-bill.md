### Fixed

- **An answer is no longer refused for the way its bill is written.** A usage or a cost in a form not read, such as the cost of a Perplexity answer, which comes as a table, had the whole answer thrown away as unreadable and asked for again, up to five times, each of them billed. The answer is now the turn, a figure that cannot be read is unknown and its usage is marked incomplete, and Perplexity's `total_cost` is the cost.
- **The answer of a model that sends its content as a list of parts is read.** Mistral's reasoning models do so, whole and in a stream. The text parts are the answer, and what the model thought is not.

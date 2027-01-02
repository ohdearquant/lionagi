### Fixed

- A plain chat goes on from the history a store gives back (`RunRequest(history=await store.history(run_id))`).
  It was refused, because each run ends with a notice of how it ended. The notices of earlier runs are left out of
  what the model is sent. The history of a run that acted is taken too: its questions, replies and results are sent
  whole, also those the earlier run had hidden or summarized.
- The system text of a conversation is still its system text when the run is read back from a store. It was sent
  as a notice among the messages, and a plain chat refused it.

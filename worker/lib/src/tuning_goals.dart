/// Workload choices change the processing strategy, never a token cap.
const tuningGoals = [
  'balanced',
  'fast',
  'sustained',
  'long_context',
  'coding',
  'quiet',
];

/// The llama benchmark chooses fast batches, incompatible with quiet drafts.
bool validLlamaGoal(Object? goal) =>
    tuningGoals.contains(goal) && goal != 'quiet';

def classification_metrics[T](expected: set[T], predicted: set[T]) -> dict:
    correct = len(expected & predicted)
    return {
        "tp": correct,
        "fp": len(predicted - expected),
        "fn": len(expected - predicted),
        "precision": correct / len(predicted) if predicted else None,
        "recall": correct / len(expected) if expected else None,
    }

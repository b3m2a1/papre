def mean(values):
    """Return the arithmetic mean of a sequence of numbers."""
    return sum(values) / len(values)


def centered(values):
    """Subtract the sample mean from each value."""
    return [value - mean(values) for value in values]

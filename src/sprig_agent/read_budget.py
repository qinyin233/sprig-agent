"""Share a response's remaining wire bytes between consecutive text reads."""

from functools import cached_property


def read_cost_cache(requests):
    """Only look ahead inside a bounded batch of explicit text reads."""
    if 2 <= len(requests) <= 16 and all(
        name == "read_file" and error is None and isinstance(args, dict)
        and "image" not in args and "cursor" not in args for name, args, error in requests
    ):
        return {}
    return None


class ReadBudget:
    """Only measure later reads if the current result exceeds its equal share."""

    def __init__(self, total, upcoming, estimate, cache):
        self.total = total
        self.upcoming = upcoming
        self.estimate = estimate
        self.cache = cache
        self.equal = total // (1 + len(upcoming))

    @cached_property
    def expanded(self):
        # The cache belongs to one response. Only keep sizes, never previews,
        # source text, read IDs, or instructions. Each suffix has a unique index.
        costs = []
        for index, (_, args, _) in enumerate(self.upcoming):
            position = len(self.upcoming) - index
            if position not in self.cache:
                self.cache[position] = self.estimate(args, ahead=index + 2)
            cost = self.cache[position]
            if cost is None:
                return self.equal
            costs.append(cost)

        # Cap the smallest results at their actual cost, then split the rest
        # evenly. Large siblings retain their share even if the batch cannot fit.
        remaining, count = self.total, 1 + len(costs)
        for cost in sorted(costs):
            # Compare before rounding. A result using exactly the floored
            # share can still release a remainder byte to the larger read.
            if cost * count >= remaining:
                break
            remaining -= cost
            count -= 1
        return remaining // count


def read_budget(available, count, placeholder, upcoming, estimate, cache):
    if cache is None or not upcoming or count != len(upcoming) + 1 or available <= 0:
        return placeholder + available // count
    return ReadBudget(available + placeholder * count, upcoming, estimate, cache)

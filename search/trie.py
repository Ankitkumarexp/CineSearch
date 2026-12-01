
class TrieNode:
    def __init__(self):
        self.children = {}
        self.is_end = False
        self.movie_titles = []


class PrefixTrie:
    def __init__(self):
        self.root = TrieNode()

    def insert(self, phrase: str):
        node = self.root
        phrase_clean = phrase.strip().lower()

        for char in phrase_clean:
            if char not in node.children:
                node.children[char] = TrieNode()
            node = node.children[char]

        if phrase not in node.movie_titles:
            node.movie_titles.append(phrase)

        node.is_end = True

    def search_prefix(self, prefix: str, limit: int | None = 5) -> list[str]:
        node = self.root
        prefix_clean = prefix.strip().lower()

        for char in prefix_clean:
            if char not in node.children:
                return []
            node = node.children[char]

        results = []
        stack = [node]

        while stack:
            current = stack.pop()

            if current.is_end:
                results.extend(current.movie_titles)

                if limit is not None and len(results) >= limit:
                    return results[:limit]

            stack.extend(current.children.values())

        return results

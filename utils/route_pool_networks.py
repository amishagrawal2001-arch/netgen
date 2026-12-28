"""The networks of a route pool, for the server that announces them and the
client that shows them. Each had its own way to count: of 16 networks from
198.51.100.0/28 the server announced one, and the client showed
198.66.100.0/28 as the last."""


def networks_of_pool(network, count):
    """`count` networks of the size of `network`: it and those right after it,
    up to the end of the address space."""
    first, size = int(network.network_address), network.num_addresses
    address = type(network.network_address)
    count = min(int(count), (2 ** network.max_prefixlen - first) // size)
    return [f"{address(first + i * size)}/{network.prefixlen}" for i in range(count)]

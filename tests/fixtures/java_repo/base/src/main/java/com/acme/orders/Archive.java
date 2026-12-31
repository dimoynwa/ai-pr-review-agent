package com.acme.orders;

import com.other.Lookup;

public class Archive {
    private final OrderRepository repository;

    public Archive(OrderRepository repository) {
        this.repository = repository;
    }

    public void purge() {
        repository.deleteAll();
    }

    public int report(Lookup lookup) {
        return lookup.service().count("c1");
    }
}

package com.acme.orders;

import com.other.Lookup;
import org.springframework.scheduling.annotation.Scheduled;

public class Archive {
    private final OrderRepository repository;

    public Archive(OrderRepository repository) {
        this.repository = repository;
    }

    public void purge() {
        repository.deleteAll();
    }

    @Scheduled(cron = "0 0 3 * * *")
    public void nightly() {
        purge();
    }

    public int report(Lookup lookup) {
        return lookup.service().count("c1");
    }
}

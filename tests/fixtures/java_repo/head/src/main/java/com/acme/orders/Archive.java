package com.acme.orders;

import com.other.Lookup;
import org.springframework.scheduling.annotation.Scheduled;

public class Archive {
    private final OrderRepository repository;

    public Archive(OrderRepository repository) {
        this.repository = repository;
    }

    public void purge() {
        String password = "Xq7rT2mZ9vB4nK8wL3pYa1Fd"; // fake secret: must reach the model masked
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

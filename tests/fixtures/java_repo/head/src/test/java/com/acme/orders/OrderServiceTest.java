package com.acme.orders;

import org.junit.jupiter.api.Test;

class OrderServiceTest {
    @Test
    void placeSavesTheOrder() {
        new OrderService(new OrderRepository()).place(new Order("1", "c1", 1000));
    }
}

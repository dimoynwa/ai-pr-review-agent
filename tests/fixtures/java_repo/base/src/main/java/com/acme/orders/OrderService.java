package com.acme.orders;

import java.util.List;

public class OrderService {
    private final OrderRepository repository;

    public OrderService(OrderRepository repository) {
        this.repository = repository;
    }

    public void place(Order order) {
        repository.save(order);
    }

    public List<Order> history(String customerId) {
        return repository.findByCustomer(customerId);
    }

    public long legacyDiscount(Order order) {
        return order.subtotalCents() / 20;
    }
}

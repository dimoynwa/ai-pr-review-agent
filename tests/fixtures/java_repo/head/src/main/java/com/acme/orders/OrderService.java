package com.acme.orders;

import java.util.List;

public class OrderService {
    private static final long MIN_SUBTOTAL_CENTS = 500;

    private final OrderRepository repository;

    public OrderService(OrderRepository repository) {
        this.repository = repository;
    }

    public void place(Order order) {
        if (order.subtotalCents() < MIN_SUBTOTAL_CENTS) {
            throw new IllegalArgumentException("order below the minimum subtotal");
        }
        repository.save(order);
    }

    public List<Order> history(String customerId) {
        return repository.findByCustomer(java.util.Objects.requireNonNull(customerId));
    }

    public int count(String customerId) {
        return history(customerId).size();
    }
}

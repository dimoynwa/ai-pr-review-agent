package com.acme.orders;

import java.util.List;

import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.PathVariable;
import org.springframework.web.bind.annotation.PostMapping;
import org.springframework.web.bind.annotation.RequestBody;
import org.springframework.web.bind.annotation.RestController;

@RestController
public class OrderController {
    private final OrderService orders;

    public OrderController(OrderService orders) {
        this.orders = orders;
    }

    @PostMapping("/orders")
    public void create(@RequestBody Order order) {
        orders.place(order);
    }

    @GetMapping("/customers/{id}/orders")
    public List<Order> history(@PathVariable String id) {
        return orders.history(id);
    }
}

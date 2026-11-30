package main

import (
	"fmt"
	"os"
)

func main() {
	if len(os.Args) != 2 || os.Args[1] != "--version" {
		os.Exit(1)
	}
	log, err := os.OpenFile("probes", os.O_WRONLY|os.O_APPEND, 0)
	if err != nil {
		panic(err)
	}
	defer log.Close()
	fmt.Fprintln(log, os.Args[0])
	fmt.Println("conda 25.1.0")
}

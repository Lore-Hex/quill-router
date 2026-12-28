// Throwaway: requires a version of golang.org/x/text with a known vulnerability
// (CVE-2022-32149, in its language package) and calls none of the vulnerable code.
package main

import (
	"fmt"

	"golang.org/x/text/width"
)

func main() {
	fmt.Println(width.Narrow.String("ok"))
}

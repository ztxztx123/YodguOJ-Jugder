import sys


def main() -> None:
    data = sys.stdin.read().split()
    if len(data) < 2:
        print(0)
        return
    a, b = int(data[0]), int(data[1])
    print(a + b)


if __name__ == "__main__":
    main()

fn main() -> i32 {
    match Percentage.try_new(-1) {
        Err(error) => { assert(error == DomainError.InvalidPercentage) }
        Ok(_) => { return 1 }
    }
    match Percentage.try_new(0) {
        Ok(original) => {
            match original.with_value(100) {
                Ok(updated) => { assert(updated.value == 100) }
                Err(_) => { return 2 }
            }
            match original.with_value(101) {
                Err(error) => { assert(error == DomainError.InvalidPercentage) }
                Ok(_) => { return 3 }
            }
            assert(original.value == 0)
        }
        Err(_) => { return 4 }
    }
    match PositiveAmount.try_new(1) {
        Ok(original) => {
            match original.with_value(0) {
                Err(error) => { assert(error == DomainError.NonPositiveAmount) }
                Ok(_) => { return 5 }
            }
            assert(original.value == 1)
        }
        Err(_) => { return 6 }
    }
    match PositiveAmount.try_new(-1) {
        Err(error) => { assert(error == DomainError.NonPositiveAmount) }
        Ok(_) => { return 7 }
    }
    match DateRange.try_new(2, 4) {
        Ok(original) => {
            match original.with_start(5) {
                Err(error) => { assert(error == DomainError.ReversedRange) }
                Ok(_) => { return 8 }
            }
            match original.with_end(1) {
                Err(error) => { assert(error == DomainError.ReversedRange) }
                Ok(_) => { return 9 }
            }
            match original.with_start(4) {
                Ok(updated) => { assert(updated.start == 4 && updated.end == 4) }
                Err(_) => { return 10 }
            }
            match original.with_end(2) {
                Ok(updated) => { assert(updated.start == 2 && updated.end == 2) }
                Err(_) => { return 11 }
            }
            assert(original.start == 2 && original.end == 4)
        }
        Err(_) => { return 12 }
    }
    let text: String = "kova"
    match NonEmptyString.try_new(move text) {
        Ok(original) => {
            let empty: String = ""
            match original.with_value(move empty) {
                Err(error) => { assert(error == DomainError.EmptyString) }
                Ok(_) => { return 13 }
            }
            assert(original.value == "kova")
            let transferred = move original
            assert(transferred.value == "kova")
        }
        Err(_) => { return 14 }
    }
    return 0
}

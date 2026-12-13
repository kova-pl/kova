declare i8 @llvm.coro.suspend(token, i1)

define internal ptr @bad(i1 %flag) presplitcoroutine {
keel.sl.entry:
  %source.local = alloca i64
  br i1 %flag, label %init, label %join
init:
  store i64 42, ptr %source.local
  br label %join
join:
  %state = call i8 @llvm.coro.suspend(token none, i1 false)
  switch i8 %state, label %keel.sl.suspend [
    i8 0, label %keel.sl.resume
    i8 1, label %keel.sl.destroy
  ]
keel.sl.resume:
  %bad = load i64, ptr %source.local
  ret ptr null
keel.sl.destroy:
  ret ptr null
keel.sl.suspend:
  ret ptr null
}

# Java OOP Notes for EP0736

## Classes and objects

A class defines the state and behavior its objects can have. For example, a LoanItem class can store an item’s label and availability. Two objects created from that class can have different labels and availability values.

## Constructors and instance methods

A constructor initializes a new object. A LoanItem constructor can take a label and set the initial availability to true. An instance method named borrow() can change availability to false for the object on which it is called. Other LoanItem objects keep their own state.

## Encapsulation and inheritance

Keep the availability field private so other code uses the class’s methods to change it. A LabKit class can extend LoanItem and add a pieceCount field. Its constructor can call super(label) to initialize the inherited part of the object, then initialize the kit’s piece count.

